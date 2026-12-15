# Render runs the control server by default. compose.yaml overrides this to run the bot directly.
FROM python:3.12-slim-bookworm

LABEL org.opencontainers.image.title="ml-instagram-hangout-bot" \
      org.opencontainers.image.source="https://github.com/computer6787-ui/LLM-Insta-bot"

# yt-dlp uses Deno to solve YouTube's JavaScript challenges.
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# ffmpeg/ffprobe merge downloaded video and audio streams.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# The bot runs as the uid/gid that owns data/, logs/ and .backup/ on the host, so it can keep
# writing them through the bind mounts. 1000 is the usual first Linux account.
ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd --gid "${APP_GID}" bot \
 && useradd --uid "${APP_UID}" --gid "${APP_GID}" --create-home --shell /usr/sbin/nologin bot \
 && mkdir -p /home/bot/.cache /app \
 && chown bot:bot /home/bot/.cache /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first, so a code-only change reuses this layer. requirements.lock pins the
# versions the bot last ran with; a package it does not list installs at its latest version.
COPY requirements.txt requirements.lock ./
RUN pip install -r requirements.txt -c requirements.lock

COPY --chown=bot:bot . .

USER bot
CMD ["python", "control_server.py"]
