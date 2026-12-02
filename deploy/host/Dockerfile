# Loft + Pigeon on a server: the desktop app, its team server, a virtual screen (so you can watch and sign in to Reddit), and the MCP over HTTP.
# Build from the repo root:  docker build -f deploy/host/Dockerfile -t pigeon-host .   (or use docker-compose.yml)
# NOT built or run on the machine this was written on (no Docker daemon there): the first `docker compose build` is its first test.

# The dashboard (a static export) and the Pigeon extension are gitignored build outputs: build both here.
FROM node:22-bookworm-slim AS web
WORKDIR /src
COPY web ./web
RUN mkdir -p pigeon && cd web && npm ci && npm run build

FROM node:22-bookworm-slim AS ext
WORKDIR /src/extension
COPY extension ./
RUN npm ci && npm run build:firefox

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
        tini curl xvfb xauth x11vnc novnc websockify \
        libgtk-3-0 libdbus-glib-1-2 libxt6 libx11-xcb1 libasound2 fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md /build/
COPY pigeon /build/pigeon
COPY --from=web /src/pigeon/web_ui /build/pigeon/web_ui
RUN pip install --no-cache-dir "/build[client,server,mcp]" && rm -rf /build

# The browser (~1.3 GB) goes in the image, outside the data volume, so a restart never downloads it again (the pigeon user owns it, below).
ENV XDG_CACHE_HOME=/opt/cache
RUN mkdir -p /opt/cache && pigeon fetch-browser && chmod -R a+rX /opt/cache

COPY --from=ext /src/extension/.output/firefox-mv3 /opt/pigeon-extension
COPY deploy/host/entrypoint.sh /entrypoint.sh

RUN useradd --system --create-home --home-dir /data/home --uid 10001 pigeon && mkdir -p /data/server && chown -R pigeon /data /opt/cache && chmod +x /entrypoint.sh  # Camoufox writes its fontconfig into the cache at every launch
ENV HOME=/data/home DISPLAY=:99 PYTHONUNBUFFERED=1 PIGEON_EXTENSION_SRC=/opt/pigeon-extension PIGEON_MAX_LIVE_PROFILES=2
USER pigeon
WORKDIR /data/home
VOLUME /data

# Everything listens on 127.0.0.1 inside; Caddy (docker-compose.yml) is the only thing that faces the internet, and only for /mcp and /health.
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s CMD curl -fsS http://127.0.0.1:4430/health || exit 1
ENTRYPOINT ["tini", "--", "/entrypoint.sh"]
