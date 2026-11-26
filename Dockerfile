FROM node:22-bookworm-slim AS dashboard
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.13.10 AS uv
FROM python:3.12-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home autotube \
    && install -d -o autotube -g autotube -m 0700 /data /data/videos /data/logs
WORKDIR /app/backend
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --extra media --no-python-downloads
COPY backend/alembic.ini ./
COPY backend/app ./app
COPY backend/autotube ./autotube
COPY backend/migrations ./migrations
COPY fixtures /app/fixtures
COPY --from=dashboard /build/dist /app/frontend/dist
ENV AUTOTUBE_DATABASE_URL=sqlite:////data/autotube.db \
    AUTOTUBE_RESEARCH_CHECKPOINT_PATH=/data/research-checkpoints.db \
    AUTOTUBE_VIDEO_CHECKPOINT_PATH=/data/video-checkpoints.db \
    AUTOTUBE_YOUTUBE_CHECKPOINT_PATH=/data/youtube-checkpoints.db \
    AUTOTUBE_CLOUDFLARE_USAGE_PATH=/data/cloudflare-usage.db \
    AUTOTUBE_VIDEO_OUTPUT_DIR=/data/videos \
    AUTOTUBE_LOG_DIR=/data/logs \
    AUTOTUBE_KOKORO_MODEL_PATH=/models/kokoro-v1.0.onnx \
    AUTOTUBE_KOKORO_VOICES_PATH=/models/voices-v1.0.bin \
    AUTOTUBE_YOUTUBE_UPLOADS_ENABLED=false \
    AUTOTUBE_YOUTUBE_NONPRIVATE_ENABLED=false \
    PYTHONDONTWRITEBYTECODE=1
USER autotube
EXPOSE 8000
STOPSIGNAL SIGTERM
CMD [".venv/bin/python", "-m", "autotube.local_service", "--host", "0.0.0.0"]
