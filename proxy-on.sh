#!/usr/bin/env bash
# Enable the Ollama proxy: set openai_base_url in config.toml, start proxy, open Codex.
set -euo pipefail
cd "$(dirname "$0")"
CONFIG="$HOME/.codex/config.toml"

[ -f .env ] && { set -a; . ./.env; set +a; }
PORT="${PORT:-8788}"

# Ensure openai_base_url points to proxy
if grep -q '^#.*openai_base_url' "$CONFIG" 2>/dev/null; then
  sed -i '' 's/^#.*openai_base_url.*/openai_base_url = "http:\/\/127.0.0.1:'"${PORT}"'\/v1"/' "$CONFIG"
elif ! grep -q '^openai_base_url' "$CONFIG" 2>/dev/null; then
  sed -i '' '1a\
openai_base_url = "http://127.0.0.1:'"${PORT}"'/v1"
' "$CONFIG"
fi

# Start proxy if not running
up() { curl -fs "http://127.0.0.1:${PORT}/" >/dev/null 2>&1; }
if up; then
  echo "✓ proxy already running on :${PORT}"
else
  if [ ! -d .venv ]; then
    python3 -m venv .venv
    ./.venv/bin/pip install -q -r requirements.txt
  fi
  nohup ./.venv/bin/uvicorn main:app --host 127.0.0.1 --port "${PORT}" >"$(pwd)/proxy.log" 2>&1 &
  for _ in $(seq 1 20); do up && break; sleep 0.3; done
  up && echo "✓ proxy started on :${PORT}" || { echo "✗ proxy failed"; exit 1; }
fi

echo "→ launching Codex"
open -a "/Applications/Codex.app"
echo "✓ done — gpt-5.4-mini → Ollama (${OLLAMA_MODEL:-nemotron-3-super:cloud}), other models → OpenAI direct"
