# syntax=docker/dockerfile:1

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8080 \
    STORAGE_DIR=/data/hls \
    FFMPEG_BIN=ffmpeg \
    FFPROBE_BIN=ffprobe

# FFmpeg + curl (healthcheck). No build tools are needed at runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates gosu \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py ./
COPY app ./app
COPY templates ./templates
COPY static ./static
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh

RUN chmod +x /usr/local/bin/entrypoint.sh \
    && useradd --create-home --uid 10001 appuser \
    && mkdir -p /data/hls /tmp/hls-to-mp4 \
    && chown -R appuser:appuser /app /data /tmp/hls-to-mp4

# Starts as root only to fix the volume ownership, then drops to appuser.
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT}/api/health" || exit 1

# Railway provides $PORT. Shell form expands it at runtime.
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*' --timeout-keep-alive 30"]
