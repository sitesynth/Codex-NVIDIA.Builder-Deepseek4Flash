# codex-ollama-proxy

Route the **Codex desktop app** to Ollama while keeping GPT models working, by
sitting between the app and the real ChatGPT backend — the same trick as the
`zai` proxy (Claude Code → Z.AI), adapted for Codex's `/responses` protocol.

```
Desktop Codex
  ├─ chatgpt_base_url = http://127.0.0.1:8788   →  this proxy
  │      ├─ model = gpt-5.x            → passthrough to https://chatgpt.com  (GPT unaffected)
  │      └─ model = nemotron-3-...     → Ollama (http://localhost:11434/v1)
  └─ model_catalog_json = .../custom_catalog.json  →  "Nemotron (Ollama)" shows up in the picker
```

## Run

```bash
cp .env.example .env      # tweak OLLAMA_MODEL if needed
./start.sh                # http://127.0.0.1:8788, creates .venv on first run
```

Health check: `curl -s localhost:8788/` → `{"status":"ok",...}`

## Wire up the desktop app

Back up first — config edits have broken the app before:
```bash
tar -czf ~/codex-backup-$(date +%s).tar.gz -C ~ .codex
```

Add to `~/.codex/config.toml` (exact key location to confirm on first launch):
```toml
chatgpt_base_url = "http://127.0.0.1:8788"
model_catalog_json = "/Users/miguelaprossine/codex-ollama-proxy/custom_catalog.json"
```
Then fully quit (`Cmd+Q`) and relaunch Codex.

If the app refuses to start, remove the two keys and relaunch (or restore the backup).

## Workflow

**Step 1 — capture the protocol (CAPTURE=1, default).**
With the proxy running and `chatgpt_base_url` set, send ONE message in the app
using a normal GPT model. A file appears in `captures/…-responses.log` containing
the exact request + streamed response of the `/responses` call. That tells us
whether the desktop's protocol matches Ollama's `/v1/responses` (then it's pure
passthrough, like zai) or needs a translation layer.

**Step 2 — route the Ollama model.**
Pick "Nemotron (Ollama)" in the picker. The proxy already forwards that slug to
`OLLAMA_BASE`. If the captured formats differ, the translation goes in the
`if to_ollama:` branch of `main.py` (`_stream_upstream` call).

## Files
- `main.py` — FastAPI proxy (routing + passthrough + capture)
- `custom_catalog.json` — adds the Ollama model to the desktop picker
- `.env.example` — UPSTREAM / OLLAMA_BASE / OLLAMA_MODEL / CAPTURE
- `start.sh` — venv bootstrap + uvicorn
- `captures/` — protocol capture logs (step 1)

## Open questions (validate on first run)
1. Does the desktop honor `chatgpt_base_url` over plain `http://` (no TLS)?
2. Exact config section for `chatgpt_base_url` / `model_catalog_json` (top-level vs `[features]`).
3. Does the desktop's `/responses` payload match Ollama's, or need translation?
4. Auth: GPT passthrough forwards the OAuth `Authorization` header; the Ollama
   branch drops it. Confirm the backend accepts the forwarded token unchanged.
