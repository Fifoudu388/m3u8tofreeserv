"""Application configuration, loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

APP_NAME = "HLS to MP4 Downloader"
APP_VERSION = "1.0.0"

# A download link stays valid for exactly 6 hours after a conversion succeeds.
LINK_TTL_SECONDS = 6 * 60 * 60


def _int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, value)


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(minimum, value)


@dataclass(frozen=True)
class Settings:
    """Runtime settings. All values come from environment variables."""

    app_name: str = APP_NAME
    version: str = APP_VERSION

    # File and link policy
    link_ttl_seconds: int = LINK_TTL_SECONDS
    max_file_bytes: int = _int("MAX_FILE_MB", 512) * 1024 * 1024
    max_segment_bytes: int = _int("MAX_SEGMENT_MB", 64) * 1024 * 1024
    max_playlist_bytes: int = _int("MAX_PLAYLIST_KB", 4096) * 1024
    max_duration_seconds: int = _int("MAX_DURATION_SECONDS", 3 * 60 * 60, minimum=10)
    max_video_height: int = _int("MAX_VIDEO_HEIGHT", 1080, minimum=144)

    # Job policy
    job_timeout_seconds: int = _int("JOB_TIMEOUT_SECONDS", 30 * 60, minimum=60)
    max_concurrent_jobs: int = _int("MAX_CONCURRENT_JOBS", 2, minimum=1)
    max_queued_jobs: int = _int("MAX_QUEUED_JOBS", 4, minimum=0)
    segment_concurrency: int = _int("SEGMENT_CONCURRENCY", 6, minimum=1)
    cleanup_interval_seconds: int = _int("CLEANUP_INTERVAL_SECONDS", 60, minimum=5)
    rate_limit_conversions: int = _int("RATE_LIMIT_CONVERSIONS", 6, minimum=1)
    rate_limit_window_seconds: int = _int("RATE_LIMIT_WINDOW_SECONDS", 15 * 60, minimum=10)

    # Network policy
    allow_private_network: bool = _bool("ALLOW_PRIVATE_NETWORK", False)
    request_timeout_seconds: float = _float("REQUEST_TIMEOUT_SECONDS", 30.0, minimum=5.0)

    # Storage: "local" (Railway volume) or "s3" (S3-compatible object storage)
    storage_backend: str = os.getenv("STORAGE_BACKEND", "local").strip().lower()
    storage_dir: Path = Path(os.getenv("STORAGE_DIR", "/data/hls"))
    s3_bucket: str | None = os.getenv("S3_BUCKET") or None
    s3_region: str = os.getenv("S3_REGION", "auto")
    s3_endpoint: str | None = os.getenv("S3_ENDPOINT") or None
    s3_access_key: str | None = os.getenv("S3_ACCESS_KEY_ID") or None
    s3_secret_key: str | None = os.getenv("S3_SECRET_ACCESS_KEY") or None
    s3_prefix: str = os.getenv("S3_PREFIX", "hls-to-mp4").strip("/") or "hls-to-mp4"
    s3_addressing_style: str = os.getenv("S3_ADDRESSING_STYLE", "auto").strip().lower()

    # Media tooling
    ffmpeg_bin: str = os.getenv("FFMPEG_BIN", "ffmpeg")
    ffprobe_bin: str = os.getenv("FFPROBE_BIN", "ffprobe")
    user_agent: str = os.getenv(
        "SOURCE_USER_AGENT",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36 HLS-to-MP4/1.0",
    )

    # Public URL used to build download links (optional, inferred from the request)
    public_base_url: str | None = os.getenv("PUBLIC_BASE_URL") or None

    # Extra allowed CORS origins, e.g. "https://example.com,https://foo.app"
    cors_origins: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            origin.strip()
            for origin in os.getenv("CORS_ORIGINS", "").split(",")
            if origin.strip()
        )
    )

    @property
    def max_file_mb(self) -> int:
        return self.max_file_bytes // (1024 * 1024)


@lru_cache
def get_settings() -> Settings:
    return Settings()
