"""Conversion job manager: queueing, real progress, expiry and cleanup."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .config import Settings
from .errors import (
    AppError,
    CapacityError,
    ConversionError,
    ConversionTimeoutError,
    FileTooLargeError,
    JobNotFoundError,
    JobNotReadyError,
    LinkExpiredError,
    StorageUnavailableError,
)
from .hls import HlsDownloader
from .media import convert_stream
from .security import RateLimiter, SafeFetcher, redact_url, validate_outbound_url
from .storage import StorageBackend

logger = logging.getLogger(__name__)

JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,80}$")

# Progress windows (percent of the whole job).
P_ANALYZE = 4.0
P_DOWNLOAD = 62.0
P_CONVERT = 28.0
P_FINALIZE = 5.0
P_ANALYZE_END = P_ANALYZE
P_DOWNLOAD_END = P_ANALYZE + P_DOWNLOAD
P_CONVERT_END = P_DOWNLOAD_END + P_CONVERT


class JobStatus(str, Enum):
    PENDING = "pending"
    ANALYZING = "analyzing"
    DOWNLOADING = "downloading"
    CONVERTING = "converting"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    ERROR = "error"
    EXPIRED = "expired"


PHASE_LABELS = {
    JobStatus.PENDING: "En attente",
    JobStatus.ANALYZING: "Analyse du flux",
    JobStatus.DOWNLOADING: "Téléchargement",
    JobStatus.CONVERTING: "Conversion",
    JobStatus.FINALIZING: "Finalisation",
    JobStatus.COMPLETED: "Terminé",
    JobStatus.ERROR: "Erreur",
    JobStatus.EXPIRED: "Expiré",
}

ACTIVE_STATES = {
    JobStatus.PENDING,
    JobStatus.ANALYZING,
    JobStatus.DOWNLOADING,
    JobStatus.CONVERTING,
    JobStatus.FINALIZING,
}


def new_job_id() -> str:
    return secrets.token_urlsafe(24)


def _find_app_error(error: BaseException | None) -> AppError | None:
    """Dig through ExceptionGroup wrappers for a user facing error."""
    if error is None:
        return None
    if isinstance(error, AppError):
        return error
    if isinstance(error, BaseExceptionGroup):
        for nested in error.exceptions:
            found = _find_app_error(nested)
            if found is not None:
                return found
    return None


def format_duration(seconds: float | None) -> str | None:
    if seconds is None or seconds <= 0:
        return None
    total = int(round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {secs:02d} s"
    return f"{secs} s"


def format_size(size: int | None) -> str | None:
    if size is None or size <= 0:
        return None
    if size >= 1024**3:
        return f"{size / 1024**3:.2f} Go"
    if size >= 1024**2:
        return f"{size / 1024**2:.1f} Mo"
    return f"{max(1, size // 1024)} Ko"


def to_iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


@dataclass
class Job:
    id: str
    status: JobStatus = JobStatus.PENDING
    progress: float = 0.0
    message: str = "Conversion en file d'attente."
    source_host: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    expires_at: float | None = None
    download_url: str | None = None
    storage_key: str | None = None
    filename: str | None = None
    file_size: int | None = None
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    mode: str | None = None
    error: dict[str, str] | None = None
    segments_total: int = 0
    speed: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    @property
    def phase(self) -> str:
        return PHASE_LABELS[self.status]


@dataclass
class DownloadInfo:
    key: str
    filename: str
    size: int | None


class JobManager:
    def __init__(self, settings: Settings, storage: StorageBackend, limiter: RateLimiter):
        self.settings = settings
        self.storage = storage
        self.limiter = limiter
        self._jobs: dict[str, Job] = {}
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_jobs)
        self._cleanup_task: asyncio.Task | None = None
        self._closing = False

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self._cleanup_task = asyncio.create_task(self._cleanup_loop(), name="cleanup-loop")

    async def shutdown(self) -> None:
        self._closing = True
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
        tasks = [job.task for job in self._jobs.values() if job.task and not job.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def counts(self) -> dict[str, int]:
        active = sum(1 for job in self._jobs.values() if job.status in ACTIVE_STATES)
        waiting = sum(1 for job in self._jobs.values() if job.status is JobStatus.PENDING)
        return {
            "active": active,
            "waiting": waiting,
            "running": active - waiting,
            "max_concurrent": self.settings.max_concurrent_jobs,
        }

    # ------------------------------------------------------------------ creation
    async def create_job(self, source_url: str, referer: str | None, base_url: str) -> Job:
        cleaned = await validate_outbound_url(source_url, self.settings)
        capacity = self.settings.max_concurrent_jobs + self.settings.max_queued_jobs
        if sum(1 for job in self._jobs.values() if job.status in ACTIVE_STATES) >= capacity:
            raise CapacityError(
                "Trop de conversions en cours. Réessayez dans quelques minutes."
            )

        job = Job(
            id=new_job_id(),
            source_host=redact_url(cleaned).split("://", 1)[-1],
        )
        self._jobs[job.id] = job
        job.task = asyncio.create_task(
            self._run(job, cleaned, referer, base_url), name=f"job-{job.id[:8]}"
        )
        logger.info("Job %s created for host %s", job.id, job.source_host)
        return job

    # ------------------------------------------------------------------ pipeline
    async def _run(self, job: Job, source_url: str, referer: str | None, base_url: str) -> None:
        work_dir = Path(tempfile.mkdtemp(prefix=f"hls-{job.id[:8]}-", dir=self._temp_root()))
        try:
            async with self._semaphore:
                timeout = self.settings.job_timeout_seconds
                async with asyncio.timeout(timeout):
                    await self._process(job, source_url, referer, base_url, work_dir)
        except (asyncio.TimeoutError, TimeoutError):
            self._fail(job, ConversionTimeoutError())
        except asyncio.CancelledError:
            job.status = JobStatus.ERROR
            job.error = {"code": "cancelled", "message": "Conversion interrompue."}
            job.message = "Conversion interrompue."
            job.updated_at = time.time()
            logger.info("Job %s cancelled", job.id)
            return
        except AppError as exc:
            self._fail(job, exc)
        except Exception as exc:  # pragma: no cover - unexpected
            nested = _find_app_error(exc)
            if nested is not None:
                self._fail(job, nested)
            else:
                logger.exception("Job %s failed unexpectedly", job.id)
                self._fail(job, ConversionError())
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _temp_root(self) -> Path:
        root = Path(tempfile.gettempdir()) / "hls-to-mp4"
        root.mkdir(parents=True, exist_ok=True)
        return root

    async def _process(
        self,
        job: Job,
        source_url: str,
        referer: str | None,
        base_url: str,
        work_dir: Path,
    ) -> None:
        settings = self.settings
        self._update(job, JobStatus.ANALYZING, 1.5, "Analyse de la playlist HLS…")

        async def on_download_progress(phase: str, done: float, total: float, message: str) -> None:
            ratio = 0.0 if total <= 0 else min(1.0, max(0.0, done / total))
            self._update(
                job,
                JobStatus.DOWNLOADING,
                P_ANALYZE_END + ratio * P_DOWNLOAD,
                message,
            )

        async with SafeFetcher(settings, referer) as fetcher:
            downloader = HlsDownloader(fetcher, settings, work_dir, on_download_progress)
            prepared = await downloader.prepare(source_url)

            job.duration = prepared.duration
            job.segments_total = prepared.segment_count
            self._update(
                job,
                JobStatus.CONVERTING,
                P_DOWNLOAD_END,
                "Assemblage et conversion en MP4…",
            )

            output = work_dir / "output.mp4"
            convert_timeout = max(60, settings.job_timeout_seconds - int(time.time() - job.created_at))
            last_update = 0.0

            def on_convert_progress(fraction: float) -> None:
                nonlocal last_update
                now = time.time()
                if now - last_update < 0.4 and fraction < 1.0:
                    return
                last_update = now
                self._update(
                    job,
                    JobStatus.CONVERTING,
                    P_DOWNLOAD_END + fraction * P_CONVERT,
                    "Conversion en MP4…" if fraction < 1 else "Fichier MP4 produit.",
                )

            info, mode = await convert_stream(
                settings,
                prepared,
                output,
                on_progress=on_convert_progress,
                timeout=convert_timeout,
                log=lambda message: logger.info("Job %s: %s", job.id, message),
            )

            job.mode = mode
            job.width = info.width
            job.height = info.height
            if info.duration:
                job.duration = info.duration

            self._update(job, JobStatus.FINALIZING, P_CONVERT_END, "Vérification du MP4…")
            size = output.stat().st_size
            if size > settings.max_file_bytes:
                raise FileTooLargeError(
                    f"Fichier trop volumineux ({format_size(size)}). "
                    f"Maximum : {settings.max_file_mb} Mo."
                )

            self._update(
                job, JobStatus.FINALIZING, P_CONVERT_END + 2, "Enregistrement du fichier temporaire…"
            )
            key = await self.storage.save_file(job.id, output)
            stored_size = await self.storage.file_size(key) or size

            expires_at = time.time() + settings.link_ttl_seconds
            filename = f"video-{job.id[:10]}.mp4"
            job.storage_key = key
            job.filename = filename
            job.file_size = stored_size
            job.completed_at = time.time()
            job.expires_at = expires_at
            job.download_url = f"{base_url.rstrip('/')}/download/{job.id}"
            job.status = JobStatus.COMPLETED
            job.progress = 100.0
            job.message = "Conversion terminée. Le lien est valable 6 heures."
            job.updated_at = time.time()

            try:
                await self._write_meta(job)
            except AppError:
                # Without metadata the link could never be served: remove the file.
                await self.storage.delete_file(key)
                raise
        logger.info(
            "Job %s completed: %s bytes, %.1fs, mode=%s",
            job.id,
            job.file_size,
            (job.completed_at or time.time()) - job.created_at,
            job.mode,
        )

    def _update(self, job: Job, status: JobStatus, progress: float, message: str) -> None:
        if job.status is JobStatus.ERROR:
            return
        job.status = status
        # Progress must never go backwards, even when a track restarts a phase.
        job.progress = round(min(100.0, max(job.progress, max(0.0, progress))), 1)
        job.message = message
        job.updated_at = time.time()

    def _fail(self, job: Job, error: AppError) -> None:
        job.status = JobStatus.ERROR
        job.error = error.as_dict()
        job.message = error.message
        job.updated_at = time.time()
        logger.warning("Job %s failed: %s", job.id, error.code)

    async def _write_meta(self, job: Job) -> None:
        payload = self._meta_payload(job)
        try:
            await self.storage.write_meta(job.id, payload)
        except StorageUnavailableError as exc:
            logger.warning("Job %s metadata write failed: %s", job.id, exc.code)
            raise

    @staticmethod
    def _meta_payload(job: Job) -> dict:
        return {
            "id": job.id,
            "status": job.status.value,
            "created_at": job.created_at,
            "completed_at": job.completed_at,
            "expires_at": job.expires_at,
            "file_size": job.file_size,
            "duration": job.duration,
            "width": job.width,
            "height": job.height,
            "mode": job.mode,
            "filename": job.filename,
            "storage_key": job.storage_key,
            "source_host": job.source_host,
        }

    # ------------------------------------------------------------------ queries
    def _from_meta(self, meta: dict) -> Job:
        status_raw = meta.get("status") or JobStatus.COMPLETED.value
        try:
            status = JobStatus(status_raw)
        except ValueError:
            status = JobStatus.COMPLETED
        job = Job(
            id=str(meta.get("id") or ""),
            status=status,
            progress=100.0 if status is JobStatus.COMPLETED else 0.0,
            message="Conversion terminée." if status is JobStatus.COMPLETED else "",
            source_host=str(meta.get("source_host") or ""),
            created_at=float(meta.get("created_at") or time.time()),
            updated_at=float(meta.get("completed_at") or time.time()),
            completed_at=meta.get("completed_at"),
            expires_at=meta.get("expires_at"),
            storage_key=meta.get("storage_key"),
            filename=meta.get("filename"),
            file_size=meta.get("file_size"),
            duration=meta.get("duration"),
            width=meta.get("width"),
            height=meta.get("height"),
            mode=meta.get("mode"),
        )
        return job

    def snapshot(self, job: Job, base_url: str | None = None) -> dict:
        expires_in = None
        if job.expires_at is not None:
            expires_in = max(0, int(job.expires_at - time.time()))
        download_url = job.download_url
        if download_url is None and job.status is JobStatus.COMPLETED and base_url:
            download_url = f"{base_url.rstrip('/')}/download/{job.id}"
        return {
            "id": job.id,
            "status": job.status.value,
            "phase": job.phase,
            "progress": round(job.progress, 1),
            "message": job.message,
            "created_at": to_iso(job.created_at),
            "updated_at": to_iso(job.updated_at),
            "completed_at": to_iso(job.completed_at),
            "expires_at": to_iso(job.expires_at),
            "expires_in": expires_in,
            "download_url": download_url,
            "file_size": job.file_size,
            "file_size_label": format_size(job.file_size),
            "duration": round(job.duration, 1) if job.duration else None,
            "duration_label": format_duration(job.duration),
            "resolution": f"{job.width}x{job.height}" if job.width and job.height else None,
            "mode": job.mode,
            "error": job.error,
            "segments_total": job.segments_total,
            "link_ttl_seconds": self.settings.link_ttl_seconds,
        }

    async def status(self, job_id: str, base_url: str | None = None) -> dict:
        if not JOB_ID_RE.match(job_id):
            raise JobNotFoundError()
        job = self._jobs.get(job_id)
        if job is not None:
            if job.status is JobStatus.EXPIRED:
                raise LinkExpiredError()
            return self.snapshot(job, base_url)

        # After a restart or redeploy the metadata is restored from storage so
        # that valid download links keep working.
        meta = await self.storage.read_meta(job_id)
        if meta is None:
            raise JobNotFoundError()
        restored = self._from_meta(meta)
        if self._is_expired(restored):
            await self._expire(restored.id, restored.storage_key)
            raise LinkExpiredError()
        return self.snapshot(restored, base_url)

    async def download_info(self, job_id: str) -> DownloadInfo:
        if not JOB_ID_RE.match(job_id):
            raise JobNotFoundError()
        job = self._jobs.get(job_id)
        if job is not None:
            if job.status is JobStatus.EXPIRED:
                raise LinkExpiredError()
            if job.status in ACTIVE_STATES:
                raise JobNotReadyError()
            if job.status is JobStatus.ERROR:
                raise JobNotFoundError()
            if self._is_expired(job):
                await self._expire(job.id, job.storage_key)
                raise LinkExpiredError()
            if not job.storage_key:
                raise LinkExpiredError()
            size = await self.storage.file_size(job.storage_key)
            if size is None:
                await self._expire(job.id, job.storage_key)
                raise LinkExpiredError()
            return DownloadInfo(key=job.storage_key, filename=job.filename or f"{job.id}.mp4", size=size)

        meta = await self.storage.read_meta(job_id)
        if meta is None:
            raise JobNotFoundError()
        restored = self._from_meta(meta)
        if self._is_expired(restored) or not restored.storage_key:
            await self._expire(restored.id, restored.storage_key)
            raise LinkExpiredError()
        size = await self.storage.file_size(restored.storage_key)
        if size is None:
            await self._expire(restored.id, restored.storage_key)
            raise LinkExpiredError()
        return DownloadInfo(
            key=restored.storage_key,
            filename=restored.filename or f"{restored.id}.mp4",
            size=size,
        )

    async def stream_file(self, key: str):
        async for chunk in self.storage.open_stream(key):
            yield chunk

    @staticmethod
    def _is_expired(job: Job) -> bool:
        return job.expires_at is not None and time.time() >= float(job.expires_at)

    # ------------------------------------------------------------------ cleanup
    async def _expire(self, job_id: str, storage_key: str | None) -> None:
        if storage_key:
            await self.storage.delete_file(storage_key)
        await self.storage.delete_meta(job_id)
        job = self._jobs.get(job_id)
        if job is not None:
            job.status = JobStatus.EXPIRED
            job.storage_key = None
            job.download_url = None
            job.message = "Lien expiré, fichier supprimé."
            job.error = {
                "code": "link_expired",
                "message": "Ce lien a expiré. Les fichiers sont supprimés après 6 heures.",
            }
            job.updated_at = time.time()
        logger.info("Job %s expired and removed from storage", job_id)

    async def cleanup_once(self) -> int:
        """Delete expired files and metadata. Returns the number of removed jobs."""
        removed = 0
        now = time.time()

        for job in list(self._jobs.values()):
            if job.status is JobStatus.COMPLETED and self._is_expired(job):
                await self._expire(job.id, job.storage_key)
                removed += 1
            elif job.status in {JobStatus.EXPIRED, JobStatus.ERROR} and now - job.updated_at > 3600:
                self._jobs.pop(job.id, None)
            elif job.status is JobStatus.COMPLETED and job.expires_at and job.expires_at < now - 3600:
                self._jobs.pop(job.id, None)

        # Orphans and jobs created by another instance (after a restart or redeploy).
        try:
            metas = await self.storage.list_meta()
        except Exception:  # pragma: no cover - storage hiccup
            logger.warning("Cleanup could not list stored metadata")
            metas = []

        known = set(self._jobs)
        for meta in metas:
            job_id = str(meta.get("id") or "")
            if not JOB_ID_RE.match(job_id):
                continue
            expires_at = meta.get("expires_at")
            if expires_at is None:
                continue
            if now >= float(expires_at):
                await self._expire(job_id, meta.get("storage_key"))
                removed += 1
            elif job_id not in known:
                logger.info("Recovered job %s from storage metadata", job_id)
                self._jobs[job_id] = self._from_meta(meta)

        self.limiter.cleanup()
        return removed

    async def _cleanup_loop(self) -> None:
        while not self._closing:
            try:
                await asyncio.sleep(self.settings.cleanup_interval_seconds)
            except asyncio.CancelledError:
                return
            try:
                removed = await self.cleanup_once()
                if removed:
                    logger.info("Cleanup removed %s expired job(s)", removed)
            except asyncio.CancelledError:
                return
            except Exception:  # pragma: no cover - keep the loop alive
                logger.exception("Cleanup iteration failed")