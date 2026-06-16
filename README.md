# Codex → NVIDIA Build API Proxy

FastAPI proxy that lets **Codex desktop** use NVIDIA Build API models (DeepSeek, Mistral, Llama, etc.) while keeping all `~/.codex/` state intact — trust levels, AGENTS.md, MCP servers, session history.

```
Codex desktop
  └─ openai_base_url = http://127.0.0.1:8788/v1
        ├─ model = gpt-5.4-mini  →  NVIDIA Build API  (your chosen model)
        ├─ compaction request    →  chatgpt.com/backend-api/codex  (gpt-5.4)
        └─ other GPT models      →  chatgpt.com/backend-api/codex  (passthrough)
```

**What it handles:**
- Translates OpenAI Responses API (`input[]` + `instructions`) → Chat Completions and back
- zstd-compressed request bodies (Codex compresses everything, sometimes without headers)
- WebSocket and HTTP streaming (`ws://` + `http://`)
- Tool calls with full conversation history (function_call / function_call_output items)
- Auto-compaction routed to ChatGPT so long sessions stay stable
- `system` messages hoisted to front (required by many vLLM-backed models)


## Setup

### 1. Get an NVIDIA API key

Sign up at [build.nvidia.com](https://build.nvidia.com) → API Keys → Create Key.  
Free tier includes credits for most models. Browse available models at `https://integrate.api.nvidia.com/v1/models`.

### 2. Install dependencies

```bash
cd codex-ollama-proxy
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Configure

```bash
cp .env.example .env
# Edit .env and set NVIDIA_API_KEY
```

Key `.env` settings:

| Variable | Default | Description |
|---|---|---|
| `NVIDIA_API_KEY` | — | Your NVIDIA Build API key (required) |
| `NVIDIA_MODEL` | `deepseek-ai/deepseek-v4-flash` | Model to use for inference |
| `MASK_MODEL` | `gpt-5.4-mini` | Codex model name that gets routed to NVIDIA |
| `COMPACT_MODEL` | `gpt-5.4` | Model used for auto-compaction (ChatGPT passthrough) |

### 4. Wire up Codex

Add to `~/.codex/config.toml`:

```toml
openai_base_url = "http://127.0.0.1:8788/v1"
chatgpt_base_url = "http://127.0.0.1:8788"
model_context_window = 128000
model_auto_compact_token_limit = 100000
```

Back up first:
```bash
tar -czf ~/codex-backup-$(date +%s).tar.gz -C ~ .codex
```

### 5. Start the proxy

```bash
./proxy-on.sh    # starts proxy + opens Codex
# or manually:
source .env && uvicorn main:app --host 127.0.0.1 --port 8788
```

Health check:
```bash
curl -s localhost:8788/
# {"status":"ok","nvidia_model":"deepseek-ai/deepseek-v4-flash",...}
```

Switch back to normal GPT:
```bash
./proxy-off.sh
```


## Choosing a model

Test which models support tool calling on your account:

```bash
curl -s https://integrate.api.nvidia.com/v1/models \
  -H "Authorization: Bearer $NVIDIA_API_KEY" | python3 -c "
import json,sys
for m in json.load(sys.stdin)['data']: print(m['id'])
"
```

Models confirmed to work with full tool-call sequences (as of June 2026):

| Model | Notes |
|---|---|
| `deepseek-ai/deepseek-v4-flash` | Best: handles long tool histories, fast |
| `deepseek-ai/deepseek-v4-pro` | Slower but more capable |
| `meta/llama-3.3-70b-instruct` | Good fallback, ~9s latency |

To switch model, change `NVIDIA_MODEL` in `.env` and restart the proxy.


## Files

| File | Purpose |
|---|---|
| `main.py` | FastAPI proxy — routing, translation, streaming |
| `proxy-on.sh` | Enable proxy in config + start + open Codex |
| `proxy-off.sh` | Disable proxy in config + stop |
| `.env.example` | Config template |
| `requirements.txt` | Python dependencies |
