# syntax=docker/dockerfile:1.7
FROM nvidia/cuda:12.8.1-runtime-ubuntu22.04

ARG DEBIAN_FRONTEND=noninteractive
ARG PYPI_INDEX_URL=https://pypi.org/simple
ARG HF_ENDPOINT=https://huggingface.co
ARG YUE2_WHL_NAME=yue2_infer-0.1.5-py3-none-any.whl

LABEL org.opencontainers.image.source="https://github.com/verdantflarehub/verdantflare-app-music"
LABEL org.opencontainers.image.title="VerdantFlare Music YuE2"
LABEL org.opencontainers.image.version="0.1.1"
LABEL org.opencontainers.image.licenses="CC-BY-NC-4.0"

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        software-properties-common git curl ca-certificates ffmpeg \
        libsndfile1 libsndfile1-dev build-essential libffi-dev libssl-dev \
    && add-apt-repository -y ppa:deadsnakes/ppa \
    && apt-get update \
    && apt-get install -y --no-install-recommends python3.11 python3.11-dev python3.11-venv \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 1) Lightweight control-plane venv (FastAPI + Uvicorn + Station GPU Guard, zero VRAM)
COPY pyproject.toml .
COPY verdantflare_yue2 ./verdantflare_yue2
RUN python3.11 -m venv /opt/venv-control \
    && /opt/venv-control/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv-control/bin/pip install --no-cache-dir --index-url "${PYPI_INDEX_URL}" .

# 2) Isolated GPU worker venv for YuE2-3B + YuE2-Vae + SheetSage2
RUN python3.11 -m venv /opt/venv-worker \
    && /opt/venv-worker/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv-worker/bin/pip install --no-cache-dir \
        torch==2.8.0 torchaudio==2.8.0 --index-url https://download.pytorch.org/whl/cu128 \
    && /opt/venv-worker/bin/pip install --no-cache-dir --index-url "${PYPI_INDEX_URL}" \
        "huggingface-hub==0.36.2" \
        "transformers==4.57.6" \
        "accelerate>=1.0.0" \
        "safetensors>=0.4.5" \
        "soundfile>=0.12.1" \
        "scipy>=1.13.0" \
        "numpy>=1.26.0,<2.3" \
        "einops>=0.8.0" \
        "mido>=1.3.2" \
        "pretty-midi>=0.2.10" \
        "mir_eval==0.8.2" \
        "tiktoken==0.12.0" \
        "librosa>=0.10.2" \
    && curl -fsSL "${HF_ENDPOINT}/m-a-p/YuE2-3B/resolve/main/${YUE2_WHL_NAME}" -o "/tmp/${YUE2_WHL_NAME}" \
    && /opt/venv-worker/bin/pip install --no-cache-dir --no-deps "/tmp/${YUE2_WHL_NAME}" \
    && rm -f "/tmp/${YUE2_WHL_NAME}" \
    && /opt/venv-worker/bin/pip install --no-cache-dir --no-deps -e /app

COPY NOTICE.upstream.md /usr/share/licenses/music-yue2/NOTICE.upstream.md
COPY entrypoint.sh /usr/local/bin/music-yue2-entrypoint
RUN chmod 0755 /usr/local/bin/music-yue2-entrypoint \
    && /opt/venv-control/bin/python -m compileall -q /app/verdantflare_yue2

ENV YUE2_MODEL_ROOT=/models/yue2 \
    YUE2_TEMP_ROOT=/tmp/music-yue2 \
    YUE2_WORKER_PYTHON=/opt/venv-worker/bin/python \
    YUE2_HOST=0.0.0.0 \
    YUE2_PORT=8002 \
    YUE2_BACKEND_MODE=real \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    TOKENIZERS_PARALLELISM=false

VOLUME ["/models/yue2"]
EXPOSE 8002
ENTRYPOINT ["/usr/local/bin/music-yue2-entrypoint"]
