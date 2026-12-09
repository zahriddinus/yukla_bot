# Yukla Bot — container image for Northflank (or any container host).
#
# The bot runs as a long-lived background worker: it only makes outbound
# connections (Telegram long polling + media downloads), so it needs NO
# exposed port.
#
# Build:   docker build -t yukla-bot .
# Run:     docker run --env-file .env yukla-bot

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ffmpeg + ffprobe are required by yt-dlp (audio extraction / muxing) and by
# the sound effects; ca-certificates is needed for outbound HTTPS.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# deno: JS runtime yt-dlp needs to solve YouTube's "n challenge".
COPY --from=denoland/deno:bin-2.1.4 /deno /usr/local/bin/deno

WORKDIR /app

# Install Python deps first so this layer stays cached across code changes.
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# Application code.
COPY . .

# Run as a non-root user with a writable scratch space.
RUN useradd --create-home --uid 10001 app \
    && mkdir -p /app/downloads /app/data \
    && chown -R app:app /app
USER app

# No CMD port — Northflank should run this as a worker, not a web service.
CMD ["python", "bot.py"]
