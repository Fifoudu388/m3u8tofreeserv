"""HLS playlist parsing and SSRF-safe segment retrieval.

The server never lets FFmpeg touch the network: playlists and segments are
downloaded here (every URL validated), AES-128 encrypted segments are decrypted,
and FFmpeg only reads local files.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .config import Settings
from .errors import (
    AppError,
    ConversionError,
    DurationLimitError,
    FileTooLargeError,
    UnsupportedStreamError,
)
from .security import SafeFetcher

_ATTRIBUTE_RE = re.compile(r'([A-Za-z0-9-]+)=("[^"]*"|[^,]*)')
_SEGMENT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

_UNSUPPORTED_DRM_TOKENS = (
    "skd://",
    "widevine",
    "playready",
    "fairplay",
    "com.apple.streamingkeydelivery",
    "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",
)

SUPPORTED_KEY_METHODS = {"NONE", "AES-128"}

ProgressCallback = Callable[[str, float, float, str], Awaitable[None]]


def parse_attributes(raw: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in _ATTRIBUTE_RE.findall(raw):
        result[key.upper()] = value.strip().strip('"')
    return result


def _to_float(value: str | None, default: float = 0.0) -> float:
    try:
        return float(value) if value is not None else default
    except ValueError:
        return default


def _to_int(value: str | None, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except ValueError:
        return default


@dataclass
class Variant:
    uri: str
    bandwidth: int = 0
    height: int | None = None
    width: int | None = None
    codecs: str = ""
    audio_group: str | None = None


@dataclass
class Rendition:
    type: str
    group_id: str
    uri: str | None
    language: str | None = None
    name: str | None = None
    is_default: bool = False


@dataclass
class Key:
    method: str
    uri: str | None = None
    iv: bytes | None = None


@dataclass
class Segment:
    url: str
    duration: float
    sequence: int
    byterange: tuple[int, int] | None = None
    key: Key | None = None
    discontinuity: bool = False


@dataclass
class MapSection:
    """#EXT-X-MAP init section. fMP4 streams may store it inside a byte range."""

    uri: str
    byterange: tuple[int, int] | None = None


@dataclass
class MediaPlaylist:
    segments: list[Segment] = field(default_factory=list)
    target_duration: int = 0
    init_section: MapSection | None = None
    ended: bool = False

    @property
    def duration(self) -> float:
        return sum(segment.duration for segment in self.segments)


@dataclass
class MasterPlaylist:
    variants: list[Variant] = field(default_factory=list)
    renditions: list[Rendition] = field(default_factory=list)


def _check_drm(text: str) -> None:
    lowered = text.lower()
    for token in _UNSUPPORTED_DRM_TOKENS:
        if token in lowered:
            raise UnsupportedStreamError(
                "Ce flux est protégé par un système DRM. Le téléchargement est refusé."
            )


def _check_key_supported(attrs: dict[str, str]) -> None:
    method = (attrs.get("METHOD") or "").upper()
    if method and method not in SUPPORTED_KEY_METHODS:
        raise UnsupportedStreamError(
            f"Chiffrement HLS non pris en charge ({method}). Seul AES-128 est accepté."
        )
    key_format = (attrs.get("KEYFORMAT") or "identity").lower()
    if key_format not in {"identity"}:
        raise UnsupportedStreamError(
            "Ce flux utilise un format de clé propriétaire (DRM). Téléchargement refusé."
        )


def is_master_playlist(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in text or "#EXT-X-MEDIA:" in text


def parse_master(text: str, base_url: str) -> MasterPlaylist:
    playlist = MasterPlaylist()
    lines = text.splitlines()
    pending_attrs: dict[str, str] | None = None

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending_attrs = parse_attributes(line.split(":", 1)[1])
            continue
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = parse_attributes(line.split(":", 1)[1])
            playlist.renditions.append(
                Rendition(
                    type=(attrs.get("TYPE") or "").upper(),
                    group_id=attrs.get("GROUP-ID") or "",
                    uri=urljoin(base_url, attrs["URI"]) if attrs.get("URI") else None,
                    language=attrs.get("LANGUAGE"),
                    name=attrs.get("NAME"),
                    is_default=(attrs.get("DEFAULT") or "NO").upper() == "YES",
                )
            )
            continue
        if line.startswith("#"):
            continue
        if pending_attrs is not None:
            resolution = pending_attrs.get("RESOLUTION") or ""
            width = height = None
            if "x" in resolution.lower():
                try:
                    width_s, height_s = resolution.lower().split("x", 1)
                    width, height = int(width_s), int(height_s)
                except ValueError:
                    width = height = None
            playlist.variants.append(
                Variant(
                    uri=urljoin(base_url, line),
                    bandwidth=_to_int(pending_attrs.get("BANDWIDTH")),
                    width=width,
                    height=height,
                    codecs=pending_attrs.get("CODECS") or "",
                    audio_group=pending_attrs.get("AUDIO"),
                )
            )
            pending_attrs = None

    if not playlist.variants and not playlist.renditions:
        raise UnsupportedStreamError("Playlist maître HLS sans variante lisible.")
    return playlist


def parse_media(text: str, base_url: str) -> MediaPlaylist:
    playlist = MediaPlaylist()
    lines = text.splitlines()
    current_key: Key | None = None
    current_map: MapSection | None = None
    pending_duration: float | None = None
    pending_byterange: tuple[int, int] | None = None
    pending_discontinuity = False
    sequence = 0

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            sequence = _to_int(line.split(":", 1)[1])
            continue
        if line.startswith("#EXT-X-TARGETDURATION:"):
            playlist.target_duration = _to_int(line.split(":", 1)[1])
            continue
        if line.startswith("#EXT-X-ENDLIST"):
            playlist.ended = True
            continue
        if line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE"):
            continue
        if line.startswith("#EXT-X-DISCONTINUITY"):
            pending_discontinuity = True
            continue
        if line.startswith("#EXT-X-KEY:"):
            attrs = parse_attributes(line.split(":", 1)[1])
            _check_key_supported(attrs)
            method = (attrs.get("METHOD") or "NONE").upper()
            if method == "NONE":
                current_key = None
            else:
                iv_hex = (attrs.get("IV") or "").strip()
                iv: bytes | None = None
                if iv_hex:
                    if iv_hex.lower().startswith("0x"):
                        iv_hex = iv_hex[2:]
                    try:
                        iv = bytes.fromhex(iv_hex.rjust(32, "0"))
                    except ValueError as exc:
                        raise UnsupportedStreamError("IV de chiffrement HLS invalide.") from exc
                uri = attrs.get("URI")
                if not uri:
                    raise UnsupportedStreamError("Clé HLS sans URI.")
                current_key = Key(method=method, uri=urljoin(base_url, uri), iv=iv)
            continue
        if line.startswith("#EXT-X-MAP:"):
            attrs = parse_attributes(line.split(":", 1)[1])
            if attrs.get("URI"):
                current_map = MapSection(
                    uri=urljoin(base_url, attrs["URI"]),
                    byterange=_parse_byterange(attrs.get("BYTERANGE") or ""),
                )
            continue
        if line.startswith("#EXT-X-BYTERANGE:"):
            pending_byterange = _parse_byterange(line.split(":", 1)[1])
            continue
        if line.startswith("#EXTINF:"):
            pending_duration = _to_float(line.split(":", 1)[1].split(",", 1)[0])
            continue
        if line.startswith("#"):
            continue

        # Media segment URI
        if pending_duration is None:
            raise UnsupportedStreamError("Playlist HLS invalide : segment sans durée.")
        duration = max(pending_duration, 0.001)
        playlist.segments.append(
            Segment(
                url=urljoin(base_url, line),
                duration=duration,
                sequence=sequence + len(playlist.segments),
                byterange=pending_byterange,
                key=current_key,
                discontinuity=pending_discontinuity,
            )
        )
        if current_map is not None:
            playlist.init_section = current_map
        pending_duration = None
        pending_byterange = None
        pending_discontinuity = False

    if not playlist.segments:
        raise UnsupportedStreamError("Playlist HLS sans segments vidéo.")
    return playlist


def _parse_byterange(raw: str) -> tuple[int, int] | None:
    value = raw.strip()
    if not value:
        return None
    if "@" in value:
        length_s, offset_s = value.split("@", 1)
        length, offset = _to_int(length_s), _to_int(offset_s)
    else:
        length, offset = _to_int(value), 0
    if length <= 0:
        return None
    return offset, length


def _has_aac_audio(variant: Variant) -> bool:
    return "mp4a" in (variant.codecs or "").lower()


def select_variant(variants: list[Variant], max_height: int) -> Variant:
    """Prefer the best variant under the height cap, with AAC audio when possible.

    Masters often list the same video rendition twice (AAC and AC-3 groups).
    Deduplicating by URI and preferring AAC keeps the MP4 broadly compatible.
    """
    if not variants:
        raise UnsupportedStreamError("Aucune piste vidéo disponible.")

    unique: dict[str, Variant] = {}
    for variant in variants:
        previous = unique.get(variant.uri)
        if previous is None:
            unique[variant.uri] = variant
        elif _has_aac_audio(variant) or (
            not _has_aac_audio(previous) and variant.bandwidth > previous.bandwidth
        ):
            unique[variant.uri] = variant
    candidates = list(unique.values())

    capped = [variant for variant in candidates if (variant.height or 0) <= max_height]
    pool = capped or candidates
    with_aac = [variant for variant in pool if _has_aac_audio(variant)]
    if with_aac:
        pool = with_aac

    if capped:
        return max(pool, key=lambda variant: (variant.bandwidth, variant.height or 0))
    return min(pool, key=lambda variant: variant.height or 100000)


def pick_audio_uri(master: MasterPlaylist, group_id: str | None) -> str | None:
    if not group_id:
        return None
    candidates = [
        rendition
        for rendition in master.renditions
        if rendition.type == "AUDIO" and rendition.group_id == group_id and rendition.uri
    ]
    if not candidates:
        return None
    default = next((item for item in candidates if item.is_default), None)
    return (default or candidates[0]).uri


def _segment_extension(url: str, default: str = ".ts") -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    if suffix in {".ts", ".m4s", ".mp4", ".aac", ".m4a", ".cmf", ".m4v"}:
        return suffix
    return default


def _write_playlist(
    path: Path,
    entries: list[tuple[float, str, tuple[int, int] | None, bool]],
    target_duration: int,
    first_sequence: int,
    map_name: str | None,
) -> None:
    lines = [
        "#EXTM3U",
        # fMP4 init sections need HLS version 6, MPEG-TS works with version 3.
        f"#EXT-X-VERSION:{6 if map_name else 3}",
        f"#EXT-X-TARGETDURATION:{max(1, target_duration)}",
        f"#EXT-X-MEDIA-SEQUENCE:{first_sequence}",
        "#EXT-X-PLAYLIST-TYPE:VOD",
    ]
    if map_name:
        lines.append(f'#EXT-X-MAP:URI="{map_name}"')
    for duration, filename, byterange, discontinuity in entries:
        if discontinuity:
            lines.append("#EXT-X-DISCONTINUITY")
        lines.append(f"#EXTINF:{duration:.3f},")
        if byterange is not None:
            start, length = byterange
            lines.append(f"#EXT-X-BYTERANGE:{length}@{start}")
        lines.append(filename)
    lines.append("#EXT-X-ENDLIST")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@dataclass
class PreparedStream:
    video_playlist: Path
    audio_playlist: Path | None
    duration: float
    segment_count: int
    variant: Variant | None = None
    audio_language: str | None = None


class HlsDownloader:
    """Downloads a full HLS stream to a local work directory."""

    def __init__(
        self,
        fetcher: SafeFetcher,
        settings: Settings,
        work_dir: Path,
        progress: ProgressCallback,
    ):
        self._fetcher = fetcher
        self._settings = settings
        self._work_dir = work_dir
        self._progress: ProgressCallback = progress
        self._key_cache: dict[str, bytes] = {}
        self._key_lock = asyncio.Lock()
        self._bytes_downloaded = 0

    async def prepare(self, master_url: str) -> PreparedStream:
        text, base_url = await self._fetcher.get_playlist(master_url)
        _check_drm(text)

        audio_url: str | None = None
        variant: Variant | None = None
        if is_master_playlist(text):
            master = parse_master(text, base_url)
            variant = select_variant(master.variants, self._settings.max_video_height)
            audio_url = pick_audio_uri(master, variant.audio_group)
            video_text, video_base = await self._fetcher.get_playlist(variant.uri)
        else:
            video_text, video_base = text, base_url

        _check_drm(video_text)
        video = parse_media(video_text, video_base)
        audio: MediaPlaylist | None = None
        if audio_url:
            audio_text, audio_base = await self._fetcher.get_playlist(audio_url)
            audio = parse_media(audio_text, audio_base)

        total_duration = video.duration
        if total_duration > self._settings.max_duration_seconds:
            raise DurationLimitError(
                f"Vidéo trop longue ({_format_duration(total_duration)}). "
                f"Maximum : {_format_duration(self._settings.max_duration_seconds)}."
            )

        await self._progress("downloading", 0.0, 1.0, "Téléchargement des segments")
        video_share = 1.0
        if audio is not None:
            audio_duration = audio.duration or video.duration
            total_track_duration = max(video.duration + audio_duration, 0.001)
            video_share = video.duration / total_track_duration
        video_path = await self._download_playlist(
            video, self._work_dir / "video", "v", progress_base=0.0, progress_span=video_share
        )
        audio_path: Path | None = None
        if audio is not None:
            audio_path = await self._download_playlist(
                audio,
                self._work_dir / "audio",
                "a",
                progress_base=video_share,
                progress_span=1.0 - video_share,
            )

        return PreparedStream(
            video_playlist=video_path,
            audio_playlist=audio_path,
            duration=total_duration,
            segment_count=len(video.segments),
            variant=variant,
        )

    async def _download_playlist(
        self,
        playlist: MediaPlaylist,
        directory: Path,
        prefix: str,
        *,
        progress_base: float = 0.0,
        progress_span: float = 1.0,
    ) -> Path:
        directory.mkdir(parents=True, exist_ok=True)

        map_name: str | None = None
        if playlist.init_section is not None:
            init_section = playlist.init_section
            map_name = f"{prefix}_init{_segment_extension(init_section.uri, '.mp4')}"
            await self._fetch_segment(
                init_section.uri,
                directory / map_name,
                init_section.byterange,
                None,
                None,
            )

        total_weight = sum(segment.duration for segment in playlist.segments) or len(playlist.segments)
        total_segments = len(playlist.segments)
        completed = 0.0
        done_segments = 0
        entries: list[tuple[float, str, tuple[int, int] | None, bool]] = []
        counter_lock = asyncio.Lock()

        async def fetch_one(index: int, segment: Segment) -> tuple[int, str]:
            nonlocal completed, done_segments
            extension = _segment_extension(segment.url)
            filename = f"{prefix}_{index:06d}{extension}"
            destination = directory / filename
            await self._fetch_segment(
                segment.url, destination, segment.byterange, segment.key, segment.sequence
            )
            async with counter_lock:
                completed += segment.duration
                done_segments += 1
                ratio = 0.0 if total_weight <= 0 else min(1.0, completed / total_weight)
                await self._progress(
                    "downloading",
                    progress_base + ratio * progress_span,
                    1.0,
                    f"Téléchargement {done_segments}/{total_segments} segments",
                )
            return index, filename

        queue: asyncio.Queue[tuple[int, Segment]] = asyncio.Queue()
        for index, segment in enumerate(playlist.segments):
            queue.put_nowait((index, segment))

        names: dict[int, str] = {}
        workers = max(1, min(self._settings.segment_concurrency, len(playlist.segments)))

        async def worker() -> None:
            while True:
                try:
                    index, segment = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    _idx, filename = await fetch_one(index, segment)
                    names[_idx] = filename
                finally:
                    queue.task_done()

        try:
            async with asyncio.TaskGroup() as group:
                for _ in range(workers):
                    group.create_task(worker())
        except BaseExceptionGroup as group_error:
            # TaskGroup wraps worker errors: surface the first actionable one.
            for error in group_error.exceptions:
                if isinstance(error, AppError):
                    raise error
            raise

        # Every byte range was downloaded into its own file, so the local
        # playlist must not repeat EXT-X-BYTERANGE (offsets would be wrong).
        for index, segment in enumerate(playlist.segments):
            entries.append((segment.duration, names[index], None, segment.discontinuity))

        playlist_path = directory / "index.m3u8"
        _write_playlist(
            playlist_path,
            entries,
            playlist.target_duration,
            playlist.segments[0].sequence,
            map_name,
        )
        return playlist_path

    async def _fetch_segment(
        self,
        url: str,
        destination: Path,
        byterange: tuple[int, int] | None,
        key: Key | None,
        sequence: int | None,
    ) -> None:
        expected = byterange[1] if byterange else None
        max_bytes = self._settings.max_segment_bytes
        written = await self._fetcher.download_to_file(
            url,
            destination,
            max_bytes=max_bytes,
            byterange=byterange,
            expected_size=expected,
        )
        self._bytes_downloaded += written
        if self._bytes_downloaded > self._settings.max_file_bytes:
            raise FileTooLargeError(
                f"Fichier trop volumineux (limite : {self._settings.max_file_mb} Mo)."
            )

        if key is not None and key.method == "AES-128":
            sequence_iv = None
            if sequence is not None:
                sequence_iv = int(sequence).to_bytes(16, byteorder="big")
            await self._decrypt(destination, key, sequence_iv)

    async def _load_key(self, key: Key) -> bytes:
        if key.uri is None:
            raise UnsupportedStreamError("Clé AES-128 sans URI.")
        # Segments are fetched concurrently: only one worker may download a key.
        async with self._key_lock:
            cached = self._key_cache.get(key.uri)
            if cached is not None:
                return cached
            key_path = self._work_dir / f"key_{len(self._key_cache)}.bin"
            await self._fetcher.download_to_file(key.uri, key_path, max_bytes=1024)
            raw = key_path.read_bytes()
            if len(raw) != 16:
                raise UnsupportedStreamError("Clé AES-128 invalide (16 octets attendus).")
            self._key_cache[key.uri] = raw
            return raw

    async def _decrypt(self, path: Path, key: Key, sequence_iv: bytes | None) -> None:
        raw_key = await self._load_key(key)
        iv = key.iv or sequence_iv
        if iv is None:
            raise ConversionError("Chiffrement AES-128 sans IV exploitable.")
        data = path.read_bytes()
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

            decryptor = Cipher(algorithms.AES(raw_key), modes.CBC(iv)).decryptor()
            plain = decryptor.update(data) + decryptor.finalize()
            pad = plain[-1] if plain else 0
            if 1 <= pad <= 16 and plain[-pad:] == bytes([pad]) * pad:
                plain = plain[:-pad]
            path.write_bytes(plain)
        except Exception as exc:
            raise ConversionError("Impossible de déchiffrer un segment AES-128.") from exc


def _format_duration(seconds: float) -> str:
    total = int(round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {secs:02d} s"
    return f"{secs} s"
