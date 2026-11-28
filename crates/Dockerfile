# Moneypenny production image: Vue 3 SPA + Rust bot binary.
# Build from repo root: docker build -f crates/Dockerfile .
# Sidecars (Ollama, Whisper, Piper, TurboVec, MemPalace, stream bridges) stay out of process.

FROM node:22.23.5-bookworm-slim AS web-builder
WORKDIR /web
COPY bot/web/package.json bot/web/package-lock.json ./
RUN npm ci
COPY bot/web/ ./
RUN npm run build

FROM rust:1-bookworm AS rust-builder
RUN apt-get update && apt-get install -y --no-install-recommends \
    pkg-config libopus-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY crates /src/crates
WORKDIR /src/crates
ARG RUSTFLAGS=""
ENV RUSTFLAGS="${RUSTFLAGS}"
RUN cargo build --release --locked -p moneypenny

FROM debian:bookworm-slim AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl ffmpeg libopus0 pandoc python3 python3-pip \
    && pip3 install --no-cache-dir --break-system-packages yt-dlp \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 1000 moneypenny && \
    useradd -m -u 1000 -g 1000 -s /usr/sbin/nologin moneypenny

WORKDIR /app
COPY --from=rust-builder --chown=moneypenny:moneypenny /src/crates/target/release/moneypenny /app/moneypenny
COPY --from=web-builder --chown=moneypenny:moneypenny /web/dist /app/web/dist
RUN mkdir -p /app/data /music && chown -R moneypenny:moneypenny /app /music && chmod 700 /app/data

ENV BIND_ADDRESS=0.0.0.0 \
    MUSIC_DIR=/music \
    MONEYPENNY_DATA_DIR=/app/data \
    MONEYPENNY_WEB_DIST=/app/web/dist \
    BOT_RUNTIME=rust

USER moneypenny
EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD sh -c 'curl -fsS "http://127.0.0.1:${WEB_PORT:-${BOT_WEB_PORT:-3000}}/api/healthz" >/dev/null' || exit 1

ENTRYPOINT ["/app/moneypenny"]
