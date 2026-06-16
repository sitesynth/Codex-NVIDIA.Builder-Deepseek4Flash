"""
FastAPI proxy: Codex desktop -> NVIDIA Build API (with passthrough to ChatGPT backend).

  - Desktop is pointed here via openai_base_url = "http://127.0.0.1:8788/v1" in ~/.codex/config.toml
  - Requests whose model == MASK_MODEL are routed to NVIDIA Build API (OpenAI-compatible SSE).
  - Everything else streams straight through to chatgpt.com/backend-api/codex.
  - Compaction requests are rewritten to COMPACT_MODEL and forwarded to ChatGPT.

Run:  ./proxy-on.sh   (or: uvicorn main:app --host 127.0.0.1 --port 8788)
"""
import os
import time
import json
import logging
import uuid
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse, JSONResponse
import httpx
import zstandard as zstd

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("codex-nvidia")

app = FastAPI(title="Codex -> NVIDIA Proxy")

UPSTREAM      = os.getenv("UPSTREAM", "https://chatgpt.com").rstrip("/")
NVIDIA_BASE   = os.getenv("NVIDIA_BASE", "https://integrate.api.nvidia.com/v1").rstrip("/")
NVIDIA_KEY    = os.getenv("NVIDIA_API_KEY", "")
NVIDIA_MODEL  = os.getenv("NVIDIA_MODEL", "nvidia/llama-3.1-nemotron-ultra-253b-v1")
COMPACT_MODEL = os.getenv("COMPACT_MODEL", "gpt-5.4")
MASK_MODEL    = os.getenv("MASK_MODEL", "gpt-5.4-mini")
CAPTURE       = os.getenv("CAPTURE", "0") == "1"
CAPTURE_DIR   = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captures")
os.makedirs(CAPTURE_DIR, exist_ok=True)

# Tracks last active model to route model-less requests (compaction) correctly.
_LAST = {"model": None}

HOP = {"host", "content-length", "connection", "keep-alive", "transfer-encoding",
       "te", "trailers", "upgrade", "accept-encoding"}


def _fwd_headers(request: Request) -> dict:
    return {k: v for k, v in request.headers.items() if k.lower() not in HOP}


def _capture(tag: str, model, path, req_headers, body: bytes):
    if not CAPTURE:
        return None
    fn = os.path.join(CAPTURE_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}-{tag}.log")
    f = open(fn, "wb")
    f.write(f"=== REQUEST {tag} ===\n{path}\nmodel={model}\n--- headers ---\n".encode())
    f.write("\n".join(f"{k}: {v}" for k, v in req_headers.items()).encode())
    f.write(b"\n--- body ---\n" + body + b"\n=== RESPONSE (stream) ===\n")
    f.flush()
    return f


# ---------------------------------------------------------------------------
# Responses API → Chat Completions translator
# ---------------------------------------------------------------------------

def _responses_to_chat(obj: dict) -> dict:
    """Convert OpenAI Responses API request to Chat Completions format."""
    messages = []
    if obj.get("instructions"):
        messages.append({"role": "system", "content": obj["instructions"]})

    for msg in obj.get("input", []):
        msg_type = msg.get("type")

        if msg_type == "function_call_output":
            # Tool result — include tool_call_id for OpenAI-compatible APIs.
            messages.append({
                "role": "tool",
                "tool_call_id": msg.get("call_id", ""),
                "content": str(msg.get("output", "")),
            })
            continue

        if msg_type == "function_call":
            # Previous assistant tool call in history.
            args = msg.get("arguments", "{}")
            if not isinstance(args, str):
                args = json.dumps(args)
            messages.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": msg.get("call_id", ""),
                    "type": "function",
                    "function": {"name": msg.get("name", ""), "arguments": args},
                }],
            })
            continue

        role = msg.get("role", "user")
        if role == "developer":
            role = "system"
        content_raw = msg.get("content", "")

        if isinstance(content_raw, list):
            parts = []
            for block in content_raw:
                if isinstance(block, dict):
                    btype = block.get("type", "")
                    if btype == "tool_result":
                        messages.append({
                            "role": "tool",
                            "tool_call_id": block.get("tool_use_id", ""),
                            "content": str(block.get("content", "")),
                        })
                        parts = None
                        break
                    elif btype == "tool_use":
                        a_args = block.get("input", {})
                        if not isinstance(a_args, str):
                            a_args = json.dumps(a_args)
                        messages.append({
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": block.get("id", ""),
                                "type": "function",
                                "function": {"name": block.get("name", ""), "arguments": a_args},
                            }],
                        })
                        parts = None
                        break
                    else:
                        parts.append(block.get("text", json.dumps(block)))
                else:
                    parts.append(str(block))
            if parts is None:
                continue
            content = "\n".join(parts)
        else:
            content = str(content_raw)
        messages.append({"role": role, "content": content})

    # Some models reject system messages after assistant turns — hoist them all to front.
    system_msgs = [m for m in messages if m["role"] == "system"]
    non_system = [m for m in messages if m["role"] != "system"]
    messages = system_msgs + non_system

    chat_req = {
        "model": NVIDIA_MODEL,
        "messages": messages,
        "stream": True,
    }
    if obj.get("tools"):
        chat_tools = []
        for t in obj["tools"]:
            if t.get("type") == "function":
                chat_tools.append({
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters", {}),
                    }
                })
        if chat_tools:
            chat_req["tools"] = chat_tools
            chat_req["tool_choice"] = "auto"
    return chat_req


# ---------------------------------------------------------------------------
# OpenAI SSE → Responses API SSE translator
# ---------------------------------------------------------------------------

def _openai_sse_to_responses(line: bytes, resp_id: str, state: dict) -> bytes:
    """Convert one OpenAI SSE data payload to Responses API SSE events."""
    if line == b"[DONE]":
        return _finalize_response(resp_id, state)

    try:
        chunk = json.loads(line)
    except Exception:
        return b""

    # Surface-level error from provider (e.g. usage limit)
    if chunk.get("error"):
        err = chunk["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        logger.error(f"nvidia error: {msg}")
        return _finalize_response(resp_id, state)

    choice = (chunk.get("choices") or [{}])[0]
    delta = choice.get("delta") or {}
    finish_reason = choice.get("finish_reason")
    events = []

    # Reasoning content (nemotron-ultra emits this)
    reasoning = delta.get("reasoning_content") or ""
    if reasoning:
        if not state.get("reasoning_started"):
            state["reasoning_started"] = True
            events.append(f"event: response.reasoning_summary_part.added\ndata: {json.dumps({'type':'response.reasoning_summary_part.added','item_id':'rs_0','output_index':0,'summary_index':0})}\n\n")
        evt = {"type": "response.reasoning_summary_text.delta",
               "delta": reasoning, "item_id": "rs_0",
               "output_index": 0, "summary_index": 0}
        events.append(f"event: response.reasoning_summary_text.delta\ndata: {json.dumps(evt)}\n\n")

    # Text content
    content = delta.get("content") or ""
    if content:
        state["has_text"] = True
        state["text"] = state.get("text", "") + content
        evt = {"type": "response.output_text.delta",
               "delta": content, "item_id": "msg_0",
               "output_index": 0, "content_index": 0}
        events.append(f"event: response.output_text.delta\ndata: {json.dumps(evt)}\n\n")

    # Tool call deltas — OpenAI streams args in chunks, accumulate them.
    for tc_delta in delta.get("tool_calls") or []:
        idx = tc_delta.get("index", 0)
        tcs = state.setdefault("tool_calls", {})
        fn = tc_delta.get("function") or {}

        if tc_delta.get("id"):  # first chunk: has id + name
            out_idx = 1 + len(state.setdefault("output_items", []))
            tcs[idx] = {
                "id": tc_delta["id"], "name": fn.get("name", ""),
                "args": fn.get("arguments", ""), "out_idx": out_idx,
            }
            item = {"id": tc_delta["id"], "type": "function_call",
                    "name": fn.get("name", ""), "call_id": tc_delta["id"],
                    "arguments": ""}
            state["output_items"].append(item)
            events.append(f"event: response.output_item.added\ndata: {json.dumps({'type':'response.output_item.added','item':item,'output_index':out_idx})}\n\n")
        elif idx in tcs:
            tcs[idx]["args"] += fn.get("arguments", "")

    # Finish: flush accumulated tool calls, emit done events
    if finish_reason in ("stop", "tool_calls", "length"):
        events.append(_finalize_response(resp_id, state).decode())
        return "".join(events).encode() if events else b""

    return "".join(events).encode() if events else b""


def _finalize_response(resp_id: str, state: dict) -> bytes:
    events = []
    if state.get("has_text"):
        events.append(f"event: response.output_text.done\ndata: {json.dumps({'type':'response.output_text.done','text':'','item_id':'msg_0','output_index':0,'content_index':0})}\n\n")
        events.append(f"event: response.content_part.done\ndata: {json.dumps({'type':'response.content_part.done','item_id':'msg_0','output_index':0,'content_index':0,'part':{'type':'output_text','text':''}})}\n\n")
        events.append(f"event: response.output_item.done\ndata: {json.dumps({'type':'response.output_item.done','item':{'id':'msg_0','type':'message','role':'assistant'},'output_index':0})}\n\n")

    for tc in state.get("tool_calls", {}).values():
        args_str = tc.get("args", "")
        tc_id = tc["id"]
        out_idx = tc.get("out_idx", 1)
        item = {"id": tc_id, "type": "function_call",
                "name": tc["name"], "call_id": tc_id, "arguments": args_str}
        events.append(f"event: response.function_call_arguments.delta\ndata: {json.dumps({'type':'response.function_call_arguments.delta','delta':args_str,'item_id':tc_id,'output_index':out_idx,'call_id':tc_id})}\n\n")
        events.append(f"event: response.function_call_arguments.done\ndata: {json.dumps({'type':'response.function_call_arguments.done','item_id':tc_id,'output_index':out_idx,'call_id':tc_id,'arguments':args_str})}\n\n")
        events.append(f"event: response.output_item.done\ndata: {json.dumps({'type':'response.output_item.done','item':item,'output_index':out_idx})}\n\n")

    if not state.get("finalized"):
        state["finalized"] = True
        output = list(state.get("output_items", []))
        if state.get("has_text"):
            text_item = {
                "id": "msg_0", "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": state.get("text", "")}],
                "status": "completed",
            }
            output = [text_item] + output
        done = {"type": "response.completed",
                "response": {"id": resp_id, "status": "completed", "output": output}}
        events.append(f"event: response.completed\ndata: {json.dumps(done)}\n\n")

    return "".join(events).encode()


@app.get("/")
async def health():
    return {"status": "ok", "service": "codex->nvidia",
            "nvidia_model": NVIDIA_MODEL, "upstream": UPSTREAM}


async def _stream_upstream(method: str, base: str, path: str, headers: dict,
                           body: bytes, cap):
    url = base + path
    async def gen():
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(600.0),
                                         follow_redirects=True) as client:
                async with client.stream(method, url, content=body, headers=headers) as r:
                    gen.status = r.status_code
                    gen.media = r.headers.get("content-type", "application/octet-stream")
                    async for chunk in r.aiter_bytes():
                        if cap:
                            cap.write(chunk); cap.flush()
                        yield chunk
        except Exception as e:
            logger.error(f"upstream error {url}: {e}")
            yield f'{{"error":"upstream: {e}"}}'.encode()
        finally:
            if cap:
                cap.write(b"\n=== END ===\n"); cap.close()

    agen = gen()
    first = b""
    async for first in agen:
        break
    status = getattr(gen, "status", 200)
    media = getattr(gen, "media", "text/event-stream")

    async def body_iter():
        if first:
            yield first
        async for c in agen:
            yield c

    return StreamingResponse(body_iter(), status_code=status, media_type=media)


@app.websocket("/v1/responses")
async def ws_responses(ws: WebSocket):
    """WebSocket endpoint — Codex sends the request as a JSON message,
    we stream back the same Responses-API events as JSON objects."""
    await ws.accept()
    try:
        msg = await ws.receive()
        if "bytes" in msg and msg["bytes"]:
            raw = msg["bytes"]
        elif "text" in msg and msg["text"]:
            raw = msg["text"].encode()
        else:
            await ws.close()
            return
    except WebSocketDisconnect:
        return

    # Decompress zstd if needed
    plain = raw
    if raw and raw[:2] == b"\x28\xb5":
        try:
            plain = zstd.ZstdDecompressor().decompress(raw, max_output_size=200*1024*1024)
        except Exception:
            pass

    obj = None
    try:
        obj = json.loads(plain)
    except Exception:
        await ws.close(code=1003)
        return

    model = obj.get("model")
    is_compaction = False
    # compaction detection (no turn-metadata header over WS, rely on model=None)
    to_nvidia = model in (MASK_MODEL, NVIDIA_MODEL) and not is_compaction

    if to_nvidia and obj is not None:
        try:
            chat_req = _responses_to_chat(obj)
            nvidia_body = json.dumps(chat_req).encode()
        except Exception as e:
            await ws.send_text(json.dumps({"type": "error", "message": str(e)}))
            await ws.close()
            return

        resp_id = "resp_" + uuid.uuid4().hex[:24]
        nvidia_headers = {
            "content-type": "application/json",
            "authorization": f"Bearer {NVIDIA_KEY}",
        }
        state = {}
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(600.0)) as client:
                async with client.stream("POST", f"{NVIDIA_BASE}/chat/completions",
                                         content=nvidia_body,
                                         headers=nvidia_headers) as r:
                    if r.status_code != 200:
                        err = await r.aread()
                        logger.error(f"nvidia ws {r.status_code}: {err[:300]}")
                        await ws.send_text(json.dumps({"type": "response.failed", "response": {"id": resp_id, "status": "failed", "error": {"code": str(r.status_code), "message": f"nvidia {r.status_code}"}}}))
                        await ws.close()
                        return

                    # Send opening events
                    await ws.send_text(json.dumps({"type": "response.created", "response": {"id": resp_id, "status": "in_progress"}}))
                    await ws.send_text(json.dumps({"type": "response.output_item.added", "item": {"id": "msg_0", "type": "message", "role": "assistant", "content": []}, "output_index": 0}))
                    await ws.send_text(json.dumps({"type": "response.content_part.added", "item_id": "msg_0", "output_index": 0, "content_index": 0, "part": {"type": "output_text", "text": ""}}))

                    buf = b""
                    async for chunk in r.aiter_bytes():
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            line = line.strip()
                            if not line or line.startswith(b":"):
                                continue
                            if line.startswith(b"data: "):
                                line = line[6:]
                            translated = _openai_sse_to_responses(line, resp_id, state)
                            if translated:
                                # translated is SSE bytes; send each event as a JSON object
                                for evt_block in translated.split(b"\n\n"):
                                    evt_block = evt_block.strip()
                                    if not evt_block:
                                        continue
                                    for evt_line in evt_block.split(b"\n"):
                                        if evt_line.startswith(b"data: "):
                                            await ws.send_text(evt_line[6:].decode())

                    if not state.get("finalized"):
                        final = _finalize_response(resp_id, state)
                        for evt_block in final.split(b"\n\n"):
                            evt_block = evt_block.strip()
                            if not evt_block:
                                continue
                            for evt_line in evt_block.split(b"\n"):
                                if evt_line.startswith(b"data: "):
                                    await ws.send_text(evt_line[6:].decode())
        except Exception as e:
            logger.error(f"nvidia ws error: {e}")
        finally:
            try:
                await ws.close()
            except Exception:
                pass
        return

    # Passthrough: forward to ChatGPT WebSocket (upstream uses wss)
    # Fall back to HTTP POST and send result over WS
    try:
        fwd_path = "/backend-api/codex/responses"
        fwd_headers = {
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        # Carry cookies from original if any (not available over WS, skip)
        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0), follow_redirects=True) as client:
            async with client.stream("POST", UPSTREAM + fwd_path,
                                     content=plain, headers=fwd_headers) as r:
                async for chunk in r.aiter_bytes():
                    await ws.send_bytes(chunk)
    except Exception as e:
        logger.error(f"ws passthrough error: {e}")
    finally:
        try:
            await ws.close()
        except Exception:
            pass


@app.api_route("/{path:path}",
               methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def proxy(path: str, request: Request):
    raw = await request.body()

    # Codex compresses request bodies with zstd (sometimes without content-encoding header).
    enc = request.headers.get("content-encoding", "").lower()
    plain = raw
    if raw and ("zstd" in enc or raw[:2] == b"\x28\xb5"):
        try:
            plain = zstd.ZstdDecompressor().decompress(raw, max_output_size=200*1024*1024)
        except Exception:
            try:
                import io
                dctx = zstd.ZstdDecompressor()
                out = io.BytesIO()
                with dctx.stream_reader(io.BytesIO(raw)) as r:
                    out.write(r.read())
                plain = out.getvalue()
            except Exception:
                plain = raw

    model = None
    obj = None
    if plain:
        try:
            obj = json.loads(plain)
            model = obj.get("model")
        except Exception:
            pass

    full_path = "/" + path
    if request.url.query:
        full_path += "?" + request.url.query

    is_responses = "/responses" in full_path
    is_post = request.method == "POST"

    turn_meta_raw = request.headers.get("x-codex-turn-metadata", "")
    is_compaction = False
    if turn_meta_raw:
        try:
            is_compaction = json.loads(turn_meta_raw).get("request_kind") == "compaction"
        except Exception:
            pass

    if model and is_responses and is_post and not is_compaction:
        _LAST["model"] = model
    effective_model = model
    if model is None and is_responses and is_post:
        effective_model = _LAST["model"]

    to_nvidia = effective_model in (MASK_MODEL, NVIDIA_MODEL) and not is_compaction
    target = "NVIDIA" if to_nvidia else "chatgpt"
    logger.info(f"{request.method} {full_path}  model={model}"
                + (f"(~{effective_model})" if model is None and effective_model else "")
                + f"  -> {target}")

    cap = _capture("nvidia" if to_nvidia else "responses", model, full_path,
                   request.headers, raw) if is_responses and CAPTURE else None

    headers = _fwd_headers(request)

    if to_nvidia and is_responses and obj is not None:
        try:
            chat_req = _responses_to_chat(obj)
            nvidia_body = json.dumps(chat_req).encode()
        except Exception as e:
            logger.error(f"translation error: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)

        resp_id = "resp_" + uuid.uuid4().hex[:24]
        nvidia_headers = {
            "content-type": "application/json",
            "authorization": f"Bearer {NVIDIA_KEY}",
        }

        async def nvidia_stream():
            state = {}
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(600.0)) as client:
                    async with client.stream("POST", f"{NVIDIA_BASE}/chat/completions",
                                             content=nvidia_body,
                                             headers=nvidia_headers) as r:
                        if r.status_code != 200:
                            err = await r.aread()
                            logger.error(f"nvidia {r.status_code}: {err[:500]}")
                            yield f'data: {{"error":"nvidia {r.status_code}"}}\n\n'.encode()
                            yield _finalize_response(resp_id, state)
                            return

                        created = {"type": "response.created",
                                   "response": {"id": resp_id, "status": "in_progress"}}
                        yield f"event: response.created\ndata: {json.dumps(created)}\n\n".encode()
                        out_added = {"type": "response.output_item.added",
                                     "item": {"id": "msg_0", "type": "message",
                                              "role": "assistant", "content": []},
                                     "output_index": 0}
                        yield f"event: response.output_item.added\ndata: {json.dumps(out_added)}\n\n".encode()
                        # content_part.added is required before any output_text.delta;
                        # without it Codex silently drops the first text chunks.
                        part_added = {"type": "response.content_part.added",
                                      "item_id": "msg_0", "output_index": 0,
                                      "content_index": 0,
                                      "part": {"type": "output_text", "text": ""}}
                        yield f"event: response.content_part.added\ndata: {json.dumps(part_added)}\n\n".encode()

                        buf = b""
                        async for chunk in r.aiter_bytes():
                            if cap:
                                cap.write(chunk); cap.flush()
                            buf += chunk
                            while b"\n" in buf:
                                line, buf = buf.split(b"\n", 1)
                                line = line.strip()
                                if not line or line.startswith(b":"):
                                    continue
                                if line.startswith(b"data: "):
                                    line = line[6:]
                                translated = _openai_sse_to_responses(line, resp_id, state)
                                if translated:
                                    yield translated
                        # Stream ended — ensure we always emit response.completed
                        if not state.get("finalized"):
                            yield _finalize_response(resp_id, state)
            except Exception as e:
                logger.error(f"nvidia stream error: {e}")
                yield _finalize_response(resp_id, state)
            finally:
                if cap:
                    cap.write(b"\n=== END ===\n"); cap.close()

        return StreamingResponse(nvidia_stream(), status_code=200,
                                 media_type="text/event-stream")

    # GPT passthrough: remap /v1/* -> /backend-api/codex/*
    if full_path.startswith("/v1/"):
        fwd_path = "/backend-api/codex" + full_path[len("/v1"):]
    else:
        fwd_path = full_path

    fwd_body = raw
    if is_compaction and obj is not None and effective_model in (MASK_MODEL, NVIDIA_MODEL):
        try:
            obj["model"] = COMPACT_MODEL
            fwd_body = json.dumps(obj).encode()
            headers = dict(headers)
            headers.pop("content-encoding", None)
            logger.info(f"compaction: rewrote model {effective_model} -> {COMPACT_MODEL}")
        except Exception as e:
            logger.warning(f"compaction rewrite failed: {e}")

    return await _stream_upstream(request.method, UPSTREAM, fwd_path, headers, fwd_body, cap)


if __name__ == "__main__":
    import uvicorn
    logger.info(f"listening :8788  nvidia={NVIDIA_MODEL}  upstream={UPSTREAM}")
    uvicorn.run(app, host="127.0.0.1", port=8788)
