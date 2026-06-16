#!/usr/bin/env bash
# Launch Codex desktop with the Ollama proxy running.
#   1. ensure the proxy is up on :PORT  (starts it in the background if not)
#   2. wait for its health endpoint
#   3. open Codex.app
#
# Config keys must already be set in ~/.codex/config.toml:
#   chatgpt_base_url   = "http://127.0.0.1:8788"
#   model_catalog_json = "<this dir>/custom_catalog.json"
set -euo pipefail
cd "$(dirname "$0")"

[ -f .env ] && { set -a; . ./.env; set +a; }

PORT="${PORT:-8788}"
LOG="$(pwd)/proxy.log"

up() { curl -fs "http://127.0.0.1:${PORT}/" >/dev/null 2>&1; }

if up; then
  echo "✓ proxy already running on :${PORT}"
else
  echo "→ starting proxy on :${PORT} (log: ${LOG})"
  if [ ! -d .venv ]; then
    python3 -m venv .venv
    ./.venv/bin/pip install -q -r requirements.txt
  fi
  nohup ./.venv/bin/uvicorn main:app --host 127.0.0.1 --port "${PORT}" >"${LOG}" 2>&1 &
  for _ in $(seq 1 20); do up && break; sleep 0.3; done
  up && echo "✓ proxy is up" || { echo "✗ proxy failed to start; see ${LOG}"; exit 1; }
fi

# Hand the app off to launchd so the terminal is freed immediately and never blocks.
echo "→ launching Codex"
open -a "/Applications/Codex.app"
echo "✓ Codex launched (proxy stays running in the background)"
