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
ARG TARGETARCH
ARG PANDOC_VERSION=3.14
ARG TYPST_VERSION=v0.15.1
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl ffmpeg libopus0 python3 python3-pip xz-utils \
    && pip3 install --no-cache-dir --break-system-packages yt-dlp \
    && case "${TARGETARCH:-amd64}" in \
         amd64) \
           PANDOC_ARCH="amd64"; \
           PANDOC_SHA256="c5f4720cdefb3f7bdc5d07202ef579feef0d1370773c873804dd8fdaa8c4f1b8"; \
           TYPST_ARCH="x86_64-unknown-linux-musl"; \
           TYPST_SHA256="a6d077d0a95eed5a2eba715b2dae06be954f624ccbf85758a03f389ded33118c" ;; \
         arm64) \
           PANDOC_ARCH="arm64"; \
           PANDOC_SHA256="c692f3d78a415741bbbac4cdbbbe26fa7edca1f43d2301b982fbf4009cc8cf7f"; \
           TYPST_ARCH="aarch64-unknown-linux-musl"; \
           TYPST_SHA256="5aa8d74a3d906e60ea12a66ac2f37f8eef1b14cbad7182a745e393a10c23dcee" ;; \
         *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
       esac \
    && curl -fsSL "https://github.com/jgm/pandoc/releases/download/${PANDOC_VERSION}/pandoc-${PANDOC_VERSION}-linux-${PANDOC_ARCH}.tar.gz" \
       -o /tmp/pandoc.tar.gz \
    && echo "${PANDOC_SHA256}  /tmp/pandoc.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/pandoc.tar.gz -C /tmp \
    && install -m 0755 /tmp/pandoc-*/bin/pandoc /usr/local/bin/pandoc \
    && curl -fsSL "https://github.com/typst/typst/releases/download/${TYPST_VERSION}/typst-${TYPST_ARCH}.tar.xz" \
       -o /tmp/typst.tar.xz \
    && echo "${TYPST_SHA256}  /tmp/typst.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/typst.tar.xz -C /tmp \
    && install -m 0755 "/tmp/typst-${TYPST_ARCH}/typst" /usr/local/bin/typst \
    && rm -rf /tmp/pandoc.tar.gz /tmp/pandoc-* /tmp/typst.tar.xz "/tmp/typst-${TYPST_ARCH}" /var/lib/apt/lists/*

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
