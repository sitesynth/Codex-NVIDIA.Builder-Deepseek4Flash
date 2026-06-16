#!/usr/bin/env bash
# Disable the Ollama proxy: comment out openai_base_url, kill proxy.
set -euo pipefail
CONFIG="$HOME/.codex/config.toml"
PORT="${PORT:-8788}"

# Comment out openai_base_url so Codex talks to OpenAI directly
if grep -q '^openai_base_url' "$CONFIG" 2>/dev/null; then
  sed -i '' 's/^openai_base_url/# openai_base_url/' "$CONFIG"
  echo "✓ openai_base_url commented out in config.toml"
fi

# Kill proxy
pids=$(lsof -ti :"${PORT}" 2>/dev/null || true)
if [ -n "$pids" ]; then
  echo "$pids" | xargs kill -9 2>/dev/null
  echo "✓ proxy stopped"
else
  echo "✓ proxy was not running"
fi

echo "→ restart Codex to use OpenAI directly"
