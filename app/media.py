"""FFmpeg / FFprobe helpers: remux, transcode, progress and output verification."""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .errors import ConversionError, ConversionTimeoutError, FfmpegError
from .hls import PreparedStream
from .security import redact_text

REMUXABLE_VIDEO = {"h264", "hevc"}
REMUXABLE_AUDIO = {"aac", "mp3", "none", ""}


@dataclass
class MediaInfo:
    duration: float = 0.0
    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    format_name: str = ""
    bit_rate: int | None = None
    size: int = 0

    @property
    def has_video(self) -> bool:
        return bool(self.video_codec)

    @property
    def has_audio(self) -> bool:
        return bool(self.audio_codec)

    def as_dict(self) -> dict[str, object]:
        return {
            "duration": round(self.duration, 2),
            "width": self.width,
            "height": self.height,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "format": self.format_name,
            "size": self.size,
        }


async def _run_process(
    command: list[str],
    *,
    timeout: float,
    on_stdout_line: Callable[[str], None] | None = None,
) -> tuple[int, str, str]:
    """Run a subprocess with a hard timeout. Never leaks the command in errors."""
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise FfmpegError(
            f"Binaire introuvable : {command[0]}. Installez FFmpeg sur le serveur."
        ) from exc
    except OSError as exc:
        raise FfmpegError("Impossible de lancer FFmpeg.") from exc

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    async def read_stderr() -> None:
        assert process.stderr is not None
        while True:
            line = await process.stderr.readline()
            if not line:
                break
            stderr_chunks.append(line.decode("utf-8", "replace"))
            if sum(len(part) for part in stderr_chunks) > 200_000:
                del stderr_chunks[: len(stderr_chunks) // 2]

    async def read_stdout() -> None:
        assert process.stdout is not None
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace")
            stdout_chunks.append(text)
            if on_stdout_line is not None:
                on_stdout_line(text.strip())

    stderr_task = asyncio.create_task(read_stderr())
    stdout_task = asyncio.create_task(read_stdout())
    try:
        async with asyncio.timeout(timeout):
            returncode = await process.wait()
            await asyncio.gather(stderr_task, stdout_task, return_exceptions=True)
    except (asyncio.TimeoutError, TimeoutError):
        raise ConversionTimeoutError()
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        for task in (stderr_task, stdout_task):
            if not task.done():
                task.cancel()
    return returncode, "".join(stdout_chunks), "".join(stderr_chunks)


async def probe_media(settings: Settings, path: Path, *, timeout: float = 60.0) -> MediaInfo:
    command = [
        settings.ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    returncode, stdout, stderr = await _run_process(command, timeout=timeout)
    if returncode != 0:
        raise FfmpegError(
            "FFprobe n'a pas pu analyser le fichier.",
            detail=redact_text(stderr.strip()[-400:]),
        )
    try:
        payload = json.loads(stdout or "{}")
    except json.JSONDecodeError as exc:
        raise FfmpegError("Réponse FFprobe illisible.") from exc

    info = MediaInfo()
    fmt = payload.get("format") or {}
    info.format_name = str(fmt.get("format_name") or "")
    info.duration = _safe_float(fmt.get("duration"))
    info.bit_rate = _safe_int(fmt.get("bit_rate"))
    info.size = _safe_int(fmt.get("size"))

    for stream in payload.get("streams") or []:
        kind = stream.get("codec_type")
        if kind == "video" and info.video_codec is None:
            info.video_codec = stream.get("codec_name")
            info.width = _safe_int(stream.get("width")) or None
            info.height = _safe_int(stream.get("height")) or None
            if info.duration == 0:
                info.duration = _safe_float(stream.get("duration"))
        elif kind == "audio" and info.audio_codec is None:
            info.audio_codec = stream.get("codec_name")
    return info


def _safe_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _safe_int(value: object) -> int:
    try:
        return int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


async def toolchain_status(settings: Settings) -> dict[str, str]:
    """Return FFmpeg/FFprobe versions, or an error message."""
    result: dict[str, str] = {}
    for name, binary in (("ffmpeg", settings.ffmpeg_bin), ("ffprobe", settings.ffprobe_bin)):
        if shutil.which(binary) is None and not Path(binary).exists():
            result[name] = "missing"
            continue
        try:
            returncode, stdout, _stderr = await _run_process([binary, "-version"], timeout=15)
        except Exception:  # pragma: no cover - defensive
            result[name] = "error"
            continue
        first_line = stdout.splitlines()[0] if stdout else ""
        result[name] = first_line[:120] if returncode == 0 and first_line else "error"
    return result


async def probe_stream_inputs(
    settings: Settings, prepared: PreparedStream
) -> tuple[MediaInfo, MediaInfo | None]:
    """Probe the first downloaded segment of each track to choose remux or transcode.

    A probe failure is not fatal: the pipeline falls back to remux first and
    then to a full transcode.
    """
    try:
        # Probe the local playlists: a lone fMP4 fragment carries no codec
        # description, but the HLS demuxer reads the init section and finds it.
        video_info = await probe_media(settings, prepared.video_playlist)
        audio_info: MediaInfo | None = None
        if prepared.audio_playlist is not None:
            audio_info = await probe_media(settings, prepared.audio_playlist)
        return video_info, audio_info
    except (FfmpegError, ConversionError):
        return MediaInfo(), None


def choose_mode(video_info: MediaInfo, audio_info: MediaInfo | None) -> str:
    audio_codec = (audio_info.audio_codec if audio_info else video_info.audio_codec) or ""
    if (video_info.video_codec or "") in REMUXABLE_VIDEO and audio_codec.lower() in REMUXABLE_AUDIO:
        return "remux"
    return "transcode"


def _input_args(settings: Settings, prepared: PreparedStream) -> list[str]:
    args = [
        settings.ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-nostats",
        "-progress",
        "pipe:1",
        # FFmpeg reads local files only: no network protocol is allowed.
        "-protocol_whitelist",
        "file,crypto,data",
        "-allowed_extensions",
        "ALL",
        "-i",
        str(prepared.video_playlist),
    ]
    if prepared.audio_playlist is not None:
        args += ["-i", str(prepared.audio_playlist)]
    return args


def build_ffmpeg_command(settings: Settings, prepared: PreparedStream, output: Path, mode: str) -> list[str]:
    args = _input_args(settings, prepared)
    has_separate_audio = prepared.audio_playlist is not None
    if has_separate_audio:
        args += ["-map", "0:v:0", "-map", "1:a:0?"]
    else:
        args += ["-map", "0:v:0", "-map", "0:a:0?"]
    args += ["-sn", "-dn"]

    if mode == "transcode":
        args += [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-ac",
            "2",
        ]
    else:
        args += ["-c", "copy"]

    args += [
        "-movflags",
        "+faststart",
        "-max_muxing_queue_size",
        "2048",
        "-f",
        "mp4",
        str(output),
    ]
    return args


async def convert_stream(
    settings: Settings,
    prepared: PreparedStream,
    output: Path,
    *,
    on_progress: Callable[[float], None],
    timeout: float,
    log: Callable[[str], None] | None = None,
) -> tuple[MediaInfo, str]:
    """Convert the prepared stream to MP4. Returns (info, mode)."""
    video_info, audio_info = await probe_stream_inputs(settings, prepared)
    mode = choose_mode(video_info, audio_info)
    total_duration = max(prepared.duration, video_info.duration, 0.001)

    async def run(selected_mode: str) -> None:
        command = build_ffmpeg_command(settings, prepared, output, selected_mode)

        def handle_line(line: str) -> None:
            if not line.startswith("out_time_us="):
                return
            raw = line.split("=", 1)[1].strip()
            if not raw.isdigit():
                return
            seconds = int(raw) / 1_000_000
            fraction = min(1.0, max(0.0, seconds / total_duration))
            on_progress(fraction)

        returncode, _stdout, stderr = await _run_process(
            command, timeout=timeout, on_stdout_line=handle_line
        )
        if returncode != 0:
            if output.exists():
                output.unlink(missing_ok=True)
            raise FfmpegError(
                "FFmpeg a échoué pendant la conversion.",
                detail=redact_text(stderr.strip()[-500:]),
            )

    try:
        await run(mode)
    except FfmpegError:
        if mode != "remux":
            raise
        if log:
            log("Remux impossible, nouvelle tentative en transcodage H.264.")
        mode = "transcode"
        output.unlink(missing_ok=True)
        await run(mode)

    if not output.exists() or output.stat().st_size == 0:
        raise ConversionError("Le fichier MP4 n'a pas été produit.")

    info = await probe_media(settings, output)
    if not info.has_video:
        raise ConversionError("Le fichier MP4 produit ne contient aucune piste vidéo.")
    if "mp4" not in info.format_name.lower():
        raise ConversionError("Le fichier produit n'est pas un MP4 valide.")
    if info.duration <= 0.2:
        raise ConversionError("Le fichier MP4 produit a une durée invalide.")
    return info, mode
