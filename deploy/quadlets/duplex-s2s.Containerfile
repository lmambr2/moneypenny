# Local full-duplex speech-to-speech WebSocket bridge (speaks DuplexVoiceEngine protocol).
# Uses host/remote OpenAI /v1 LLM (or audio-native S2S endpoint) + optional STT + resident Piper TTS.

FROM debian:bookworm-slim

ENV PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv python3-pip ca-certificates curl libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && pip3 install --no-cache-dir --break-system-packages uv

WORKDIR /opt/moneypenny
COPY app/pyproject.toml app/uv.lock /opt/moneypenny/app/
COPY app/src /opt/moneypenny/app/src

RUN uv sync --project /opt/moneypenny/app --frozen --extra voice --no-dev

EXPOSE 8999
ENTRYPOINT ["uv", "run", "--project", "/opt/moneypenny/app", "--no-sync", "moneypenny", "serve-duplex"]
CMD ["--host", "0.0.0.0", "--port", "8999"]
