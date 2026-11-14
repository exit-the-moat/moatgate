"""OpenAI-compatible routes (plan section 5): chat, speech, transcriptions, images, model listing (section 5c)."""

from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..auth import Principal, get_principal
from ..errors import APIError
from .router import Gateway, Target, model_settings
from .toolparse import StreamParser, parse_text

WARN = "moatgate-warning"


def gw(request: Request) -> Gateway:
    return request.app.state.core.gateway


async def json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise APIError(400, "invalid_request_error", "request body must be JSON")
    if not isinstance(body, dict):
        raise APIError(400, "invalid_request_error", "request body must be a JSON object")
    return body


def require(body: dict, field: str, typ: type | tuple) -> Any:
    v = body.get(field)
    if v is None:
        raise APIError(400, "invalid_request_error", f"'{field}' is required", param=field)
    if not isinstance(v, typ):
        raise APIError(400, "invalid_request_error", f"'{field}' has the wrong type", param=field)
    return v


def warn_headers(warnings: list[str]) -> dict[str, str]:
    return {WARN: "; ".join(warnings)[:2000]} if warnings else {}


def apply_sampling(body: dict, t: Target, policy: str, warnings: list[str]) -> None:
    """Per-model sampling limits (plan section 5): reject with a clear 400, or clamp + warning header."""
    rng = t.plugin.manifest.sampling.temperature
    if not rng:
        return
    lo, hi = rng
    temp = body.get("temperature")
    if temp is None:
        body["temperature"] = lo  # a runner may default to 1.0 and reject it (df_server.py)
    elif not (lo <= float(temp) <= hi):
        what = "greedy only (temperature 0)" if hi == 0 else f"temperature {lo}-{hi}"
        if policy == "reject":
            raise APIError(400, "invalid_request_error", f"model '{t.name}' supports {what}; got temperature {temp}",
                           param="temperature")
        body["temperature"] = min(max(float(temp), lo), hi)
        warnings.append(f"temperature {temp} forced to {body['temperature']} ({t.name} is {what})")
    if hi == 0:
        for k in ("top_p", "top_k"):
            if k in body:
                if policy == "reject" and k == "top_p" and body[k] not in (None, 1, 1.0):
                    raise APIError(400, "invalid_request_error", f"model '{t.name}' is greedy only; {k} is not "
                                                                 "supported", param=k)
                body.pop(k)
                warnings.append(f"{k} ignored (greedy only)")


def cap_tokens(body: dict, t: Target, field: str = "max_tokens") -> None:
    topo = t.instance.topology
    cap = topo.max_output_tokens or topo.context
    if cap and body.get(field) and body[field] > cap:
        body[field] = cap


# ---------------------------------------------------------------------------------------------------- chat
async def chat_completions(request: Request, p: Principal = Depends(get_principal)):
    body = await json_body(request)
    model = require(body, "model", str)
    require(body, "messages", list)
    g = gw(request)
    t = await g.resolve(model, p, "chat", "POST /v1/chat/completions")
    warnings: list[str] = []
    apply_sampling(body, t, model_settings(g.core.db, t.name)["sampling_policy_openai"], warnings)
    if "max_completion_tokens" in body and "max_tokens" not in body:
        body["max_tokens"] = body.pop("max_completion_tokens")
    cap_tokens(body, t)
    body["model"] = t.name
    parse_tools = bool(body.get("tools")) and t.plugin.manifest.tool_parser != "none" \
        and body.get("tool_choice") != "none"
    inst = t.instance
    if not body.get("stream"):
        async with g.slot(inst):
            resp = await g.post_json(inst, "/v1/chat/completions", body)
        if resp.status_code >= 400:
            raise g.runner_error(resp)
        data = resp.json()
        data["model"] = t.name
        if parse_tools:
            for ch in data.get("choices", []):
                msg = ch.get("message") or {}
                text, calls = parse_text(msg.get("content") or "")
                if calls:
                    msg["content"] = text or None
                    msg["tool_calls"] = [{"id": c.id, "type": "function", "function": {
                        "name": c.name, "arguments": json.dumps(c.arguments)}} for c in calls]
                    ch["finish_reason"] = "tool_calls"
        return JSONResponse(data, headers=warn_headers(warnings))

    await g.acquire(inst)
    try:
        req = g.http.build_request("POST", inst.base_url + "/v1/chat/completions", json=body)
        resp = await g.http.send(req, stream=True)
    except Exception:
        g.release(inst)
        raise
    if resp.status_code >= 400:
        await resp.aread()
        await resp.aclose()
        g.release(inst)
        raise g.runner_error(resp)

    async def gen():
        parser = StreamParser() if parse_tools else None
        tool_index = 0
        meta: dict[str, Any] = {}
        try:
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                payload = line[6:]
                if payload.strip() == "[DONE]":
                    break
                chunk = json.loads(payload)
                chunk["model"] = t.name
                meta = {k: chunk[k] for k in ("id", "created", "object") if k in chunk}
                if not parser:
                    yield "data: " + json.dumps(chunk) + "\n\n"
                    continue
                for ch in chunk.get("choices", []):
                    delta = ch.get("delta", {})
                    content = delta.pop("content", None)
                    fin = ch.get("finish_reason")
                    events = parser.feed(content) if content else []
                    if fin:
                        events += parser.finish()
                    if delta:  # role / reasoning_content pass through
                        yield _chunk(meta, t.name, delta, None)
                    for kind, val in events:
                        if kind == "text":
                            yield _chunk(meta, t.name, {"content": val}, None)
                        else:
                            yield _chunk(meta, t.name, {"tool_calls": [{
                                "index": tool_index, "id": val.id, "type": "function",
                                "function": {"name": val.name, "arguments": json.dumps(val.arguments)}}]}, None)
                            tool_index += 1
                    if fin:
                        yield _chunk(meta, t.name, {}, "tool_calls" if tool_index else fin)
                if not chunk.get("choices") and "usage" in chunk:
                    yield "data: " + json.dumps(chunk) + "\n\n"
            yield "data: [DONE]\n\n"
        except Exception as e:  # noqa: BLE001 - mid-stream failure: tell the client in-band
            yield "data: " + json.dumps({"error": {"message": f"runner stream failed: {type(e).__name__}",
                                                   "type": "server_error"}}) + "\n\n"
        finally:
            await resp.aclose()
            g.release(inst)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=warn_headers(warnings))


def _chunk(meta: dict, model: str, delta: dict, fin: str | None) -> str:
    return "data: " + json.dumps({"id": meta.get("id", "chatcmpl-x"), "object": "chat.completion.chunk",
                                  "created": meta.get("created", int(time.time())), "model": model,
                                  "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}) + "\n\n"


async def completions(request: Request, p: Principal = Depends(get_principal)):
    body = await json_body(request)
    g = gw(request)
    t = await g.resolve(require(body, "model", str), p, "chat", "POST /v1/completions")
    body["model"] = t.name
    async with g.slot(t.instance):
        resp = await g.post_json(t.instance, "/v1/completions", body)
    if resp.status_code >= 400:
        raise g.runner_error(resp)
    return JSONResponse(resp.json())


# ---------------------------------------------------------------------------------------------------- audio
async def speech(request: Request, p: Principal = Depends(get_principal)):
    body = await json_body(request)
    require(body, "input", str)
    g = gw(request)
    t = await g.resolve(require(body, "model", str), p, "tts", "POST /v1/audio/speech")
    body["model"] = t.name
    body.setdefault("voice", "none")
    inst = t.instance
    await g.acquire(inst)
    try:
        resp = await g.http.send(g.http.build_request("POST", inst.base_url + "/v1/audio/speech", json=body),
                                 stream=True)
    except Exception:
        g.release(inst)
        raise
    if resp.status_code >= 400:
        await resp.aread()
        await resp.aclose()
        g.release(inst)
        raise g.runner_error(resp)

    async def gen():
        try:
            async for b in resp.aiter_bytes():
                yield b
        finally:
            await resp.aclose()
            g.release(inst)

    return StreamingResponse(gen(), media_type=resp.headers.get("content-type", "audio/wav"))


async def transcriptions(request: Request, p: Principal = Depends(get_principal)):
    form = await request.form()
    up = form.get("file")
    model = form.get("model")
    if up is None or not hasattr(up, "read"):
        raise APIError(400, "invalid_request_error", "'file' is required (multipart)", param="file")
    if not model:
        raise APIError(400, "invalid_request_error", "'model' is required", param="model")
    g = gw(request)
    t = await g.resolve(str(model), p, "stt", "POST /v1/audio/transcriptions")
    data: dict[str, list[str]] = {}
    for k, v in form.multi_items():  # keep repeated fields (timestamp_granularities[])
        if k != "file":
            data.setdefault(k, []).append(str(v))
    data["model"] = [t.name]
    content = await up.read()
    files = {"file": (up.filename or "audio", content, up.content_type or "application/octet-stream")}
    inst = t.instance
    if (data.get("stream") or ["false"])[0].lower() in ("true", "1"):
        # streamed transcription: SSE events (transcript.text.delta ... transcript.text.done) passed through
        await g.acquire(inst)
        try:
            req = g.http.build_request("POST", inst.base_url + "/v1/audio/transcriptions", data=data, files=files)
            resp = await g.http.send(req, stream=True)
        except Exception as e:  # noqa: BLE001
            g.release(inst)
            raise APIError(502, "api_error", f"runner did not answer: {type(e).__name__}")
        if resp.status_code >= 400:
            await resp.aread()
            await resp.aclose()
            g.release(inst)
            raise g.runner_error(resp)

        async def gen():
            try:
                async for b in resp.aiter_bytes():
                    yield b
            finally:
                await resp.aclose()
                g.release(inst)

        return StreamingResponse(gen(), media_type=resp.headers.get("content-type", "text/event-stream"))
    async with g.slot(inst):
        try:
            resp = await g.http.post(inst.base_url + "/v1/audio/transcriptions", data=data, files=files)
        except Exception as e:  # noqa: BLE001
            raise APIError(502, "api_error", f"runner did not answer: {type(e).__name__}")
    if resp.status_code >= 400:
        raise g.runner_error(resp)
    return Response(resp.content, media_type=resp.headers.get("content-type", "application/json"))


# ---------------------------------------------------------------------------------------------------- images
async def images(request: Request, p: Principal = Depends(get_principal)):
    body = await json_body(request)
    require(body, "prompt", str)
    g = gw(request)
    t = await g.resolve(require(body, "model", str), p, "image", "POST /v1/images/generations")
    fmt = body.get("response_format") or "url"
    body["model"] = t.name
    body["response_format"] = "b64_json"
    async with g.slot(t.instance):
        resp = await g.post_json(t.instance, "/v1/images/generations", body)
    if resp.status_code >= 400:
        raise g.runner_error(resp)
    data = resp.json()
    if fmt == "url":
        out = g.core.settings.outputs_dir / "images"
        out.mkdir(parents=True, exist_ok=True)
        base = str(request.base_url).rstrip("/")
        for d in data.get("data", []):
            b = d.pop("b64_json", None)
            if b:
                name = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.png"
                (out / name).write_bytes(base64.b64decode(b))
                d["url"] = f"{base}/outputs/images/{name}"
    return JSONResponse(data)


async def outputs(kind: str, name: str, request: Request, p: Principal = Depends(get_principal)):
    from fastapi.responses import FileResponse
    if kind not in ("images", "audio", "video") or "/" in name or "\\" in name or name.startswith("."):
        raise APIError(404, "not_found_error", "not found")
    f = request.app.state.settings.outputs_dir / kind / name
    if not f.is_file():
        raise APIError(404, "not_found_error", "not found")
    return FileResponse(f)


# ---------------------------------------------------------------------------------------------------- models
def openai_model(g: Gateway, name: str, p: Principal) -> dict:
    pl = g.core.registry.by_model(name)
    obj = {"id": name, "object": "model", "created": int(g.core.registry.created(name)), "owned_by": "moatgate"}
    if p.scopes.get("model_extensions", True):
        insts = g.core.controller.instances_for_model(name)
        i = next((x for x in insts if x.state == "ready"), insts[0] if insts else None)
        obj["moatgate"] = {"modality": pl.manifest.modality, "plugin": pl.id, "version": pl.manifest.version,
                             "state": i.state if i else "load_on_demand",
                             "context": i.topology.context if i else None, "cards": i.cards if i else []}
    return obj


async def openai_models(request: Request, p: Principal = Depends(get_principal)):
    g = gw(request)
    return {"object": "list", "data": [openai_model(g, n, p) for n in g.listable_names(p)]}


async def openai_model_get(model_id: str, request: Request, p: Principal = Depends(get_principal)):
    g = gw(request)
    name, _pl = g.lookup(model_id, p)
    if name not in g.listable_names(p):
        raise APIError(404, "not_found_error", f"model '{model_id}' not found", param="model", code="model_not_found")
    return openai_model(g, name, p)


ROUTES = [
    ("POST", "/v1/chat/completions", chat_completions),
    ("POST", "/v1/completions", completions),
    ("POST", "/v1/audio/speech", speech),
    ("POST", "/v1/audio/transcriptions", transcriptions),
    ("POST", "/v1/images/generations", images),
]
MODEL_ROUTES = [
    ("GET", "/v1/models", openai_models),
    ("GET", "/v1/models/{model_id:path}", openai_model_get),
]
