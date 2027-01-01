#!/usr/bin/env bash
# Manual WSL vLLM launcher with per-request timing metrics enabled.
set -euo pipefail
VENV="${QOE_VLLM_VENV:-$HOME/venvs/qwen-vllm-cu130}"
MODEL="${QOE_VLLM_MODEL:-axteam/Qwen3.5-4B-AWQ-4bit}"
HOST="${QOE_VLLM_HOST:-0.0.0.0}"
PORT="${QOE_VLLM_PORT:-8000}"
MAX_MODEL_LEN="${QOE_VLLM_MAX_MODEL_LEN:-8192}"
GPU_MEMORY_UTILIZATION="${QOE_VLLM_GPU_MEMORY_UTILIZATION:-0.85}"
MAX_NUM_SEQS="${QOE_VLLM_MAX_NUM_SEQS:-1}"
[[ -f "$VENV/bin/activate" ]] || { echo "vLLM virtual environment not found: $VENV" >&2; exit 2; }
source "$VENV/bin/activate"
command -v vllm >/dev/null || { echo "vllm executable not found in $VENV" >&2; exit 2; }
args=(serve "$MODEL" --host "$HOST" --port "$PORT" --max-model-len "$MAX_MODEL_LEN"
      --gpu-memory-utilization "$GPU_MEMORY_UTILIZATION" --max-num-seqs "$MAX_NUM_SEQS"
      --language-model-only --enable-per-request-metrics --enable-force-include-usage)
if [[ -n "${QOE_VLLM_REVISION:-}" ]]; then args+=(--revision "$QOE_VLLM_REVISION")
else echo "WARNING: QOE_VLLM_REVISION is unset; model revision is not pinned." >&2; fi
echo "Starting vLLM $(vllm --version) for $MODEL at $HOST:$PORT"
exec vllm "${args[@]}"
