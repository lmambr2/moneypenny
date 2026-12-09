# Resident GPU whisper-server (Vulkan) for AMD GPUs (e.g. R9700 on renderD129).
# Runs whisper-server directly in memory — eliminates v1's per-utterance whisper-cli cold spawns.

FROM debian:bookworm-slim AS builder

ARG WHISPER_CPP_TAG=v1.7.4
ARG WHISPER_VULKAN=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake git ca-certificates pkg-config \
        libvulkan-dev glslc \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git clone --depth 1 --branch "${WHISPER_CPP_TAG}" https://github.com/ggml-org/whisper.cpp.git . \
    && cmake -B build \
        -DCMAKE_BUILD_TYPE=Release \
        -DGGML_VULKAN=${WHISPER_VULKAN} \
        -DWHISPER_BUILD_EXAMPLES=ON \
        -DWHISPER_BUILD_SERVER=ON \
        -DWHISPER_BUILD_TESTS=OFF \
    && cmake --build build --target whisper-server -j"$(nproc)"

FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        libvulkan1 mesa-vulkan-drivers libgomp1 curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /src/build/bin/whisper-server /usr/local/bin/whisper-server
COPY --from=builder /src/build/src/libwhisper.so* /usr/local/lib/
COPY --from=builder /src/build/ggml/src/libggml*.so* /usr/local/lib/
RUN ldconfig

EXPOSE 9000
ENTRYPOINT ["/usr/local/bin/whisper-server"]
CMD ["--host", "0.0.0.0", "--port", "9000", "--model", "/models/ggml-large-v3-turbo.bin"]
