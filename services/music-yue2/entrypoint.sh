#!/usr/bin/env bash
set -euo pipefail

export YUE2_MODEL_ROOT="${YUE2_MODEL_ROOT:-/models/yue2}"
export YUE2_TEMP_ROOT="${YUE2_TEMP_ROOT:-/tmp/music-yue2}"
export VF_GPU_GUARD_STATE_PATH="${VF_GPU_GUARD_STATE_PATH:-/tmp/music-yue2/gpu_guard_state.json}"
export YUE2_HOST="${YUE2_HOST:-0.0.0.0}"
export YUE2_PORT="${YUE2_PORT:-8002}"

mkdir -p "${YUE2_TEMP_ROOT}" "$(dirname "${VF_GPU_GUARD_STATE_PATH}")"

exec /opt/venv-control/bin/uvicorn verdantflare_yue2.api:app \
    --host "${YUE2_HOST}" \
    --port "${YUE2_PORT}" \
    --workers 1 \
    --log-level info
