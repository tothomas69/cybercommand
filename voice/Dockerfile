# syntax=docker/dockerfile:1.7
#
# Cybernet Command voice service (Pipecat + faster-whisper + Kokoro).
#
# The CUDA runtime + cuDNN 9 base provides libcublas/libcudnn for CTranslate2
# (faster-whisper). Change the CUDA version with --build-arg CUDA_IMAGE=...
#
# Optional extras: --build-arg INSTALL_EXTRAS=speaker   (SpeechBrain ECAPA, pulls in torch)
#                  --build-arg INSTALL_EXTRAS=speaker,piper

ARG CUDA_IMAGE=nvidia/cuda:12.6.3-cudnn-runtime-ubuntu24.04
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.12.9

FROM ${UV_IMAGE} AS uv

FROM ${CUDA_IMAGE}

ARG INSTALL_EXTRAS=""
ARG APP_UID=1000

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    HF_HOME=/models/hf \
    MODEL_DIR=/models \
    PATH=/opt/venv/bin:$PATH

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl libgomp1 libsndfile1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /uvx /usr/local/bin/

WORKDIR /app

# Dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock .python-version README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    EXTRA_FLAGS="$(echo "$INSTALL_EXTRAS" | tr ',' '\n' | sed '/^$/d; s/^/--extra /' | tr '\n' ' ')" \
    && uv python install \
    && uv sync --frozen --no-dev --no-install-project $EXTRA_FLAGS

COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    EXTRA_FLAGS="$(echo "$INSTALL_EXTRAS" | tr ',' '\n' | sed '/^$/d; s/^/--extra /' | tr '\n' ' ')" \
    && uv sync --frozen --no-dev $EXTRA_FLAGS

# Bake openWakeWord's small pre-trained models (and its feature models) into
# the image so any pre-trained WAKE_WORD_MODEL works offline.
RUN python -c "from openwakeword.utils import download_models; download_models()"

# Run unprivileged. /models is the cache volume (Whisper, Kokoro, SpeechBrain).
# (Ubuntu 24.04 images already ship uid 1000 as "ubuntu"; reuse it if present.)
RUN (id -u ${APP_UID} >/dev/null 2>&1 \
        || useradd --uid ${APP_UID} --create-home --shell /usr/sbin/nologin cybervoice) \
    && mkdir -p /models /data/speakers \
    && chown -R ${APP_UID} /models /data
USER ${APP_UID}

EXPOSE 8810
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${VOICE_PORT:-8810}/health" > /dev/null || exit 1

CMD ["cybernet-voice"]
