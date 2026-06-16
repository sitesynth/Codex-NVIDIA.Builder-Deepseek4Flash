#!/usr/bin/env bash
# Launch the Codex -> Ollama proxy.
set -euo pipefail
cd "$(dirname "$0")"

# venv bootstrap
if [ ! -d .venv ]; then
  python3 -m venv .venv
  ./.venv/bin/pip install -q -r requirements.txt
fi

# load .env if present
if [ -f .env ]; then set -a; . ./.env; set +a; fi

exec ./.venv/bin/uvicorn main:app --host 127.0.0.1 --port "${PORT:-8788}"
