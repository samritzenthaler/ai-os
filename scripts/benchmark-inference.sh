#!/usr/bin/env bash
# Measure local inference speed with a real llama-server backend.
# Usage: scripts/benchmark-inference.sh [model-id] [--runs N] [--max-tokens N] [--json]
set -Eeuo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
MODEL="${1:-${AIOS_MODEL:-}}"
if [ "$#" -gt 0 ]; then shift; fi
ARGS=(benchmark)
if [ -n "$MODEL" ]; then ARGS+=(--model "$MODEL"); fi
if [ -n "${AIOS_MODELS_DIR:-}" ]; then ARGS+=(--models-dir "$AIOS_MODELS_DIR"); fi
if [ -n "${AIOS_LLAMA_SERVER:-}" ]; then ARGS+=(--llama-server "$AIOS_LLAMA_SERVER"); fi
exec "${PYTHON:-python3}" -m aios "${ARGS[@]}" "$@"
