# Watch-folder service with web interface:
#   docker compose up -d        (see docker-compose.yml)
# Volumes: /watch (media, read-only is enough), /config (config.json, profiles.json), /data (state, reports)
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BFC_CONFIG_DIR=/config \
    BFC_DATA_DIR=/data \
    BFC_WATCH=/watch \
    BFC_FFMPEG_DIR=/opt/ffmpeg \
    BFC_PORT=8080

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# The same LGPL FFmpeg build as the desktop packages (tools/fetch_ffmpeg.py).
COPY tools/fetch_ffmpeg.py tools/fetch_ffmpeg.py
RUN python tools/fetch_ffmpeg.py linux \
 && mv vendor/ffmpeg/linux /opt/ffmpeg \
 && rm -rf vendor \
 && /opt/ffmpeg/bin/ffmpeg -hide_banner -version | head -1

COPY broadcastchecker broadcastchecker
RUN mkdir -p /config /data /watch

EXPOSE 8080
VOLUME ["/config", "/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"BFC_PORT\"]}/healthz', timeout=4)"
ENTRYPOINT ["python", "-m", "broadcastchecker", "--server"]
