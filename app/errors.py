"""Typed application errors with user facing messages (French UI)."""

from __future__ import annotations


class AppError(Exception):
    """An error that can be shown to the user as-is."""

    code = "internal_error"
    http_status = 500

    def __init__(self, message: str | None = None, *, detail: str | None = None):
        self.message = message or self.default_message
        self.detail = detail
        super().__init__(self.message)

    default_message = "Une erreur interne est survenue."

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


class InvalidUrlError(AppError):
    code = "invalid_url"
    http_status = 400
    default_message = "URL invalide. Indiquez une adresse HLS complète en http ou https."


class InvalidRefererError(AppError):
    code = "invalid_referer"
    http_status = 400
    default_message = "Le Referer fourni est invalide."


class PrivateAddressError(AppError):
    code = "blocked_address"
    http_status = 400
    default_message = "Cette adresse réseau est bloquée pour des raisons de sécurité."


class SourceUnavailableError(AppError):
    code = "source_unavailable"
    http_status = 502
    default_message = "Flux inaccessible. Vérifiez l'URL et le Referer."


class RefererRejectedError(AppError):
    code = "referer_rejected"
    http_status = 403
    default_message = "Referer refusé par le serveur source (401/403)."


class UnsupportedStreamError(AppError):
    code = "unsupported_stream"
    http_status = 422
    default_message = "Format HLS non pris en charge."


class FileTooLargeError(AppError):
    code = "file_too_large"
    http_status = 413
    default_message = "Fichier trop volumineux."


class DurationLimitError(AppError):
    code = "duration_too_long"
    http_status = 413
    default_message = "Vidéo trop longue pour ce service."


class ConversionError(AppError):
    code = "conversion_failed"
    http_status = 500
    default_message = "Erreur lors de la conversion vidéo."


class FfmpegError(AppError):
    code = "ffmpeg_error"
    http_status = 500
    default_message = "Erreur FFmpeg pendant la conversion."


class ConversionTimeoutError(AppError):
    code = "timeout"
    http_status = 504
    default_message = "Temps maximal dépassé. La conversion a été interrompue."


class StorageUnavailableError(AppError):
    code = "storage_unavailable"
    http_status = 503
    default_message = "Stockage indisponible. Réessayez plus tard."


class CapacityError(AppError):
    code = "too_many_jobs"
    http_status = 429
    default_message = "Trop de conversions en cours. Réessayez dans quelques minutes."


class RateLimitedError(AppError):
    code = "rate_limited"
    http_status = 429
    default_message = "Trop de demandes. Attendez quelques minutes avant de réessayer."


class JobNotFoundError(AppError):
    code = "not_found"
    http_status = 404
    default_message = "Conversion introuvable."


class JobNotReadyError(AppError):
    code = "not_ready"
    http_status = 409
    default_message = "Le fichier n'est pas encore prêt."


class LinkExpiredError(AppError):
    code = "link_expired"
    http_status = 410
    default_message = "Ce lien a expiré. Les fichiers sont supprimés après 6 heures."
