"""FastAPI application: pages, REST API and the download endpoint."""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import uvicorn
from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.middleware.cors import CORSMiddleware

from .config import APP_NAME, APP_VERSION, Settings, get_settings
from .errors import AppError, RateLimitedError
from .jobs import format_duration, JobManager
from .media import toolchain_status
from .security import RateLimiter, validate_referer
from .storage import StorageBackend, init_storage, reset_storage

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

MAX_CONVERT_BODY_BYTES = 16 * 1024

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


class ConvertRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=4096)
    referer: str | None = Field(default=None, max_length=4096)


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return "unknown"


def _base_url(request: Request, settings: Settings) -> str:
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    return str(request.base_url).rstrip("/")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    settings = get_settings()
    logger.info(
        "Starting %s %s (storage=%s, max_jobs=%s, ttl=%sh)",
        APP_NAME,
        APP_VERSION,
        settings.storage_backend,
        settings.max_concurrent_jobs,
        settings.link_ttl_seconds // 3600,
    )
    if settings.allow_private_network:
        logger.warning("ALLOW_PRIVATE_NETWORK is enabled: SSRF protection is relaxed (dev only).")

    storage: StorageBackend = await init_storage(settings)
    healthy, detail = await storage.health()
    if not healthy:
        logger.error("Storage backend unhealthy: %s", detail)
    toolchain = await toolchain_status(settings)
    if toolchain.get("ffmpeg", "missing") == "missing" or toolchain.get("ffprobe") == "missing":
        logger.error("FFmpeg/FFprobe missing: %s", toolchain)

    limiter = RateLimiter(settings.rate_limit_conversions, settings.rate_limit_window_seconds)
    manager = JobManager(settings, storage, limiter)

    app.state.settings = settings
    app.state.storage = storage
    app.state.limiter = limiter
    app.state.manager = manager
    app.state.toolchain = toolchain
    await manager.start()
    try:
        yield
    finally:
        await manager.shutdown()
        await reset_storage()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=APP_NAME,
        version=APP_VERSION,
        description=(
            "Télécharge un flux HLS autorisé, le convertit en MP4 et fournit "
            "un lien direct valable 6 heures."
        ),
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
        )

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        if request.method == "POST" and request.url.path == "/api/convert":
            length = request.headers.get("content-length")
            if length and length.isdigit() and int(length) > MAX_CONVERT_BODY_BYTES:
                return JSONResponse(
                    status_code=413,
                    content={
                        "error": {
                            "code": "payload_too_large",
                            "message": "Requête trop volumineuse.",
                        }
                    },
                )
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.url.path == "/" or request.url.path.startswith("/static"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; img-src 'self' data:; style-src 'self'; "
                "script-src 'self'; connect-src 'self'; base-uri 'none'; "
                "form-action 'self'; frame-ancestors 'none'; object-src 'none'"
            )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(AppError)
    async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
        headers = {}
        if isinstance(exc, RateLimitedError):
            headers["Retry-After"] = str(settings.rate_limit_window_seconds)
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": exc.as_dict()},
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        field = ".".join(str(part) for part in first.get("loc", []) if part != "body")
        message = "URL M3U8 manquante ou invalide."
        if field == "referer":
            message = "Le champ Referer est invalide."
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "invalid_request", "message": message}},
        )

    router = APIRouter()

    @router.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        cfg = request.app.state.settings
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "request": request,
                "ttl_hours": cfg.link_ttl_seconds // 3600,
                "max_file_mb": cfg.max_file_mb,
                "max_duration_label": format_duration(cfg.max_duration_seconds),
                "version": APP_VERSION,
            },
        )

    @router.post("/api/convert", status_code=202)
    async def convert(payload: ConvertRequest, request: Request) -> JSONResponse:
        cfg: Settings = request.app.state.settings
        manager: JobManager = request.app.state.manager
        limiter: RateLimiter = request.app.state.limiter

        if not limiter.hit(_client_ip(request)):
            raise RateLimitedError()

        referer = validate_referer(payload.referer, cfg)
        job = await manager.create_job(payload.url, referer, _base_url(request, cfg))
        body = manager.snapshot(job)
        body["status_url"] = f"/api/status/{job.id}"
        return JSONResponse(status_code=202, content=body, headers={"Location": body["status_url"]})

    @router.get("/api/status/{job_id}")
    async def status(job_id: str, request: Request) -> JSONResponse:
        manager: JobManager = request.app.state.manager
        cfg: Settings = request.app.state.settings
        body = await manager.status(job_id, _base_url(request, cfg))
        return JSONResponse(content=body)

    async def _download(job_id: str, request: Request) -> StreamingResponse:
        manager: JobManager = request.app.state.manager
        info = await manager.download_info(job_id)
        filename = (info.filename or f"{job_id}.mp4").replace('"', "")
        headers = {
            "Content-Type": "video/mp4",
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "Accept-Ranges": "none",
            "X-Content-Type-Options": "nosniff",
        }
        if info.size:
            headers["Content-Length"] = str(info.size)
        return StreamingResponse(
            manager.stream_file(info.key),
            media_type="video/mp4",
            headers=headers,
        )

    @router.get("/download/{job_id}")
    async def download(job_id: str, request: Request) -> StreamingResponse:
        return await _download(job_id, request)

    @router.get("/api/download/{job_id}")
    async def api_download(job_id: str, request: Request) -> StreamingResponse:
        return await _download(job_id, request)

    @router.get("/api/health")
    async def health(request: Request) -> JSONResponse:
        cfg: Settings = request.app.state.settings
        storage: StorageBackend = request.app.state.storage
        manager: JobManager = request.app.state.manager
        storage_ok, _detail = await storage.health()
        toolchain: dict[str, str] = request.app.state.toolchain
        ffmpeg_ok = all(value not in {"missing", "error"} for value in toolchain.values())
        healthy = storage_ok and ffmpeg_ok
        return JSONResponse(
            status_code=200 if healthy else 503,
            content={
                "status": "ok" if healthy else "degraded",
                "version": APP_VERSION,
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "checks": {
                    "storage": {"ok": storage_ok, "backend": storage.name},
                    "ffmpeg": {"ok": ffmpeg_ok, **toolchain},
                },
                "jobs": manager.counts(),
                "limits": {
                    "max_file_mb": cfg.max_file_mb,
                    "max_duration_seconds": cfg.max_duration_seconds,
                    "link_ttl_seconds": cfg.link_ttl_seconds,
                    "max_concurrent_jobs": cfg.max_concurrent_jobs,
                },
            },
        )

    app.include_router(router)
    return app


if __name__ == "__main__":  # pragma: no cover
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
