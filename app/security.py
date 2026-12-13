"""URL validation and SSRF protection for outbound stream requests."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

import anyio
import httpx

from .config import Settings
from .errors import (
    FileTooLargeError,
    InvalidRefererError,
    InvalidUrlError,
    PrivateAddressError,
    RefererRejectedError,
    SourceUnavailableError,
    UnsupportedStreamError,
)

MAX_URL_LENGTH = 4096
MAX_REDIRECTS = 5

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "instance-data",
}
_BLOCKED_SUFFIXES = (
    ".local",
    ".localhost",
    ".internal",
    ".intranet",
    ".home.arpa",
    ".lan",
    ".onion",
)

REDIRECT_CODES = {301, 302, 303, 307, 308}


def normalize_url(raw: str, *, label: str = "URL") -> str:
    """Validate the shape of an http(s) URL and return a clean version."""
    if not isinstance(raw, str):
        raise InvalidUrlError(f"{label} invalide : texte attendu.")
    value = raw.strip()
    if not value:
        raise InvalidUrlError(f"{label} manquante.")
    if len(value) > MAX_URL_LENGTH:
        raise InvalidUrlError(f"{label} trop longue (max {MAX_URL_LENGTH} caractères).")
    if _CONTROL_CHARS.search(value) or any(ch.isspace() for ch in value):
        raise InvalidUrlError(f"{label} invalide : caractères interdits.")
    try:
        parts = urlsplit(value)
    except ValueError as exc:  # pragma: no cover - defensive
        raise InvalidUrlError(f"{label} invalide.") from exc

    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise InvalidUrlError(f"{label} invalide : seul http ou https est accepté.")
    host = parts.hostname
    if not host:
        raise InvalidUrlError(f"{label} invalide : nom d'hôte manquant.")
    if parts.username or parts.password:
        raise InvalidUrlError(f"{label} invalide : identifiants intégrés refusés.")
    try:
        port = parts.port
    except ValueError as exc:
        raise InvalidUrlError(f"{label} invalide : port incorrect.") from exc

    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"

    path = parts.path or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def _resolve_sync(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({info[4][0].split("%")[0] for info in infos})


def _is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


async def assert_public_host(host: str, port: int, *, allow_private: bool) -> None:
    """Reject hosts that resolve to private, loopback or reserved addresses."""
    hostname = host.strip().lower().rstrip(".")
    if not hostname:
        raise InvalidUrlError("Nom d'hôte invalide.")
    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(_BLOCKED_SUFFIXES):
        raise PrivateAddressError("Nom d'hôte local ou interne bloqué.")

    literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None

    if literal is not None:
        if not allow_private and not _is_public(literal):
            raise PrivateAddressError()
        return

    try:
        addresses = await asyncio.to_thread(_resolve_sync, hostname, port or 443)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise SourceUnavailableError(
            "Impossible de résoudre le nom de domaine du flux."
        ) from exc
    if not addresses:
        raise SourceUnavailableError("Le domaine du flux n'a pas d'adresse réseau.")

    for raw_ip in addresses:
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise PrivateAddressError() from exc
        if not allow_private and not _is_public(ip):
            raise PrivateAddressError(
                "Le flux pointe vers une adresse réseau privée, locale ou réservée."
            )


async def validate_outbound_url(url: str, settings: Settings) -> str:
    """Full validation: URL shape, then DNS resolution against the SSRF blocklist."""
    cleaned = normalize_url(url)
    parts = urlsplit(cleaned)
    await assert_public_host(
        parts.hostname or "",
        parts.port or (443 if parts.scheme == "https" else 80),
        allow_private=settings.allow_private_network,
    )
    return cleaned


def validate_referer(raw: str | None, settings: Settings) -> str | None:
    """Validate a user supplied Referer header (used as-is, never fetched)."""
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        cleaned = normalize_url(value, label="Referer")
    except InvalidUrlError as exc:
        raise InvalidRefererError(exc.message) from exc
    if _CONTROL_CHARS.search(value):
        raise InvalidRefererError("Referer invalide : caractères de contrôle.")
    # The Referer is only sent as a header, so no DNS check is needed here.
    return cleaned


def origin_of(url: str) -> str | None:
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def source_headers(settings: Settings, referer: str | None, *, for_segment: bool = False) -> dict[str, str]:
    """Build request headers sent to the source CDN. Never includes secrets."""
    headers = {
        "User-Agent": settings.user_agent,
        "Accept": "*/*" if for_segment else "application/vnd.apple.mpegurl, application/x-mpegURL, text/plain, */*",
        "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.6",
    }
    if referer:
        headers["Referer"] = referer
        origin = origin_of(referer)
        if origin:
            headers["Origin"] = origin
    return headers


def redact_url(url: str) -> str:
    """Return a log-safe form of a URL: scheme and host only."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "[invalid-url]"
    if not parts.hostname:
        return "[invalid-url]"
    return f"{parts.scheme}://{parts.hostname}"


def redact_text(text: str) -> str:
    """Remove any URL (and its query string tokens) from tool output."""
    return re.sub(r"https?://[^\s\"'<>]+", "[url]", text)


class SafeFetcher:
    """HTTP client that re-validates every hop and every segment URL."""

    def __init__(self, settings: Settings, referer: str | None = None):
        self._settings = settings
        self._referer = referer
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.request_timeout_seconds, connect=10.0),
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": settings.user_agent},
            limits=httpx.Limits(max_connections=settings.segment_concurrency + 4, max_keepalive_connections=8),
        )

    async def __aenter__(self) -> "SafeFetcher":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.aclose()

    async def _request(self, url: str, headers: dict[str, str]) -> tuple[httpx.Response, str]:
        """GET with manual redirect handling. Returns the open response and final URL."""
        current = await validate_outbound_url(url, self._settings)
        for _hop in range(MAX_REDIRECTS + 1):
            try:
                request = self._client.build_request("GET", current, headers=headers)
                response = await self._client.send(request, stream=True)
            except httpx.TimeoutException as exc:
                raise SourceUnavailableError("Le serveur source ne répond pas (délai dépassé).") from exc
            except httpx.HTTPError as exc:
                raise SourceUnavailableError("Connexion au flux impossible.") from exc

            if response.status_code in REDIRECT_CODES:
                location = response.headers.get("location")
                await response.aclose()
                if not location:
                    raise SourceUnavailableError("Redirection HTTP invalide.")
                current = await validate_outbound_url(urljoin(current, location), self._settings)
                continue

            if response.status_code in {401, 403}:
                await response.aclose()
                raise RefererRejectedError()
            if response.status_code in {404, 410}:
                await response.aclose()
                raise SourceUnavailableError("Le flux n'existe plus (HTTP 404/410).")
            if response.status_code >= 400:
                await response.aclose()
                raise SourceUnavailableError(
                    f"Le serveur source a refusé la requête (HTTP {response.status_code})."
                )
            return response, current

        raise SourceUnavailableError("Trop de redirections HTTP.")

    async def get_playlist(self, url: str) -> tuple[str, str]:
        """Fetch a playlist as text. Returns (text, final_url)."""
        headers = source_headers(self._settings, self._referer)
        response, final_url = await self._request(url, headers)
        try:
            content_type = response.headers.get("content-type", "").lower()
            if "text/html" in content_type:
                raise UnsupportedStreamError(
                    "L'URL renvoie une page HTML, pas une playlist HLS."
                )
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > self._settings.max_playlist_bytes:
                    raise UnsupportedStreamError("Playlist HLS trop volumineuse.")
                chunks.append(chunk)
        finally:
            await response.aclose()

        raw = b"".join(chunks)
        if not raw.strip():
            raise UnsupportedStreamError("Playlist HLS vide.")
        try:
            text = raw.decode("utf-8-sig", errors="replace")
        except Exception as exc:  # pragma: no cover - defensive
            raise UnsupportedStreamError("Playlist HLS illisible.") from exc
        if not text.lstrip().startswith("#EXTM3U"):
            raise UnsupportedStreamError("Le contenu renvoyé n'est pas une playlist HLS.")
        return text, final_url

    async def download_to_file(
        self,
        url: str,
        destination: "anyio.Path | str",
        *,
        max_bytes: int,
        byterange: tuple[int, int] | None = None,
        expected_size: int | None = None,
    ) -> int:
        """Stream a segment (or key) to disk. Returns the number of bytes written."""
        headers = source_headers(self._settings, self._referer, for_segment=True)
        if byterange is not None:
            start, length = byterange
            headers["Range"] = f"bytes={start}-{start + length - 1}"

        response, _final = await self._request(url, headers)
        written = 0
        try:
            if byterange is not None and response.status_code != 206:
                # A 200 here would contain the whole file, not the wanted window.
                raise SourceUnavailableError(
                    "Le serveur source ignore les requêtes partielles (HTTP Range)."
                )

            content_type = response.headers.get("content-type", "").lower()
            if "text/html" in content_type or "application/json" in content_type:
                raise SourceUnavailableError("Un segment du flux a renvoyé une page invalide.")

            handle = await anyio.open_file(str(destination), "wb")
            async with handle:
                async for chunk in response.aiter_bytes(1024 * 512):
                    written += len(chunk)
                    if written > max_bytes:
                        raise FileTooLargeError("Le flux dépasse la taille maximale autorisée.")
                    await handle.write(chunk)
        finally:
            await response.aclose()

        if written == 0:
            raise SourceUnavailableError("Un segment du flux est vide.")
        if byterange is not None and expected_size is not None and written != expected_size:
            raise SourceUnavailableError("Réponse partielle invalide du serveur source.")
        return written


@dataclass
class _Bucket:
    hits: deque[float]


class RateLimiter:
    """Small in-memory sliding window limiter, keyed by client IP."""

    def __init__(self, limit: int, window_seconds: int):
        self._limit = limit
        self._window = window_seconds
        self._buckets: dict[str, _Bucket] = defaultdict(lambda: _Bucket(deque()))

    def hit(self, key: str) -> bool:
        """Record a hit. Returns False when the limit is reached."""
        now = time.monotonic()
        bucket = self._buckets[key]
        while bucket.hits and now - bucket.hits[0] > self._window:
            bucket.hits.popleft()
        if len(bucket.hits) >= self._limit:
            return False
        bucket.hits.append(now)
        return True

    def remaining(self, key: str) -> int:
        now = time.monotonic()
        bucket = self._buckets.get(key)
        if not bucket:
            return self._limit
        while bucket.hits and now - bucket.hits[0] > self._window:
            bucket.hits.popleft()
        return max(0, self._limit - len(bucket.hits))

    def cleanup(self) -> None:
        now = time.monotonic()
        for key in list(self._buckets):
            bucket = self._buckets[key]
            while bucket.hits and now - bucket.hits[0] > self._window:
                bucket.hits.popleft()
            if not bucket.hits:
                del self._buckets[key]
