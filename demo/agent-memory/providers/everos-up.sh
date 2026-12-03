#!/usr/bin/env bash
# Starts EverOS (github.com/EverMind-AI/EverOS) for the memory providers demo, on http://127.0.0.1:8050.
# EverOS has no Docker image or compose file: it is a Python service, run from its own checkout with uv.
#   - checkout: $EVEROS_DIR (default: ../everos-local/src, next to this repository's checkout), memory root:
#     $EVEROS_DIR/../root
#   - LLM and embeddings: the local Ollama (qwen2.5:7b, nomic-embed-text), no key and no paid service
#   - no reranker (Ollama has none), so EverOS answers keyword, vector and hybrid search but not agentic search
# ./everos-down.sh stops it. Log: everos.log
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT_REPO="$(cd "$HERE/../../.." && pwd)"
EVEROS_DIR="${EVEROS_DIR:-$ROOT_REPO/../everos-local/src}"
PORT="${EVEROS_PORT:-8050}"
OLLAMA=http://127.0.0.1:11434/v1
[ -x "$EVEROS_DIR/.venv/bin/everos" ] || {
  echo "EverOS is not installed: git clone https://github.com/EverMind-AI/EverOS.git $EVEROS_DIR && (cd $EVEROS_DIR && uv sync --python 3.13)" >&2
  exit 1
}
curl -sf http://127.0.0.1:11434/api/tags >/dev/null || { echo "Ollama is not running on :11434" >&2; exit 1; }
if curl -sf "http://127.0.0.1:$PORT/health" >/dev/null; then echo "everos already up on :$PORT"; exit 0; fi
ROOT="$(dirname "$EVEROS_DIR")/root"; mkdir -p "$ROOT"
[ -f "$ROOT/everos.toml" ] || (cd "$EVEROS_DIR" && .venv/bin/everos init --root "$ROOT" >/dev/null)
export EVEROS_LLM__MODEL=qwen2.5:7b EVEROS_LLM__API_KEY=ollama EVEROS_LLM__BASE_URL="$OLLAMA"
export EVEROS_LLM__RESPONSE_FORMAT_MODE="${EVEROS_RESPONSE_FORMAT_MODE:-json_object}" EVEROS_LLM__TIMEOUT_SECONDS=180
export EVEROS_EMBEDDING__MODEL=nomic-embed-text EVEROS_EMBEDDING__API_KEY=ollama EVEROS_EMBEDDING__BASE_URL="$OLLAMA"
export EVEROS_EMBEDDING__DIM=768
ulimit -n 4096 2>/dev/null || true
(cd "$EVEROS_DIR" && nohup .venv/bin/everos server start --host 127.0.0.1 --port "$PORT" --root "$ROOT" \
  </dev/null >"$HERE/everos.log" 2>&1 & echo $! >"$HERE/everos.pid")
curl -sf -o /dev/null --retry 90 --retry-connrefused --retry-delay 1 "http://127.0.0.1:$PORT/health" ||
  { echo "everos did not come up: see everos.log" >&2; exit 1; }
echo "everos up on http://127.0.0.1:$PORT"
