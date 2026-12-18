"""OpenAI-compatible routes (plan section 5): chat, speech, transcriptions, images, model listing (section 5c)."""

from __future__ import annotations

import base64
import json
import math
import os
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
MAX_UPLOAD_BYTES = int(os.environ.get("MOATGATE_MAX_UPLOAD_BYTES", str(100 * 1024 * 1024)))


def _finite_number(val: Any, field: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise APIError(400, "invalid_request_error", f"'{field}' must be a finite number", param=field)
    f = float(val)
    if not math.isfinite(f):
        raise APIError(400, "invalid_request_error", f"'{field}' must be a finite number", param=field)
    return f


async def _read_upload_limited(up: Any, max_bytes: int = MAX_UPLOAD_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await up.read(1 << 20)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise APIError(413, "request_too_large", f"uploaded file exceeds {max_bytes} byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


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
    if body.get("temperature") is not None:
        body["temperature"] = _finite_number(body["temperature"], "temperature")
    if body.get("top_p") is not None:
        tp = _finite_number(body["top_p"], "top_p")
        if not (0.0 <= tp <= 1.0):
            raise APIError(400, "invalid_request_error", "'top_p' must be between 0 and 1", param="top_p")
        body["top_p"] = tp
    if body.get("top_k") is not None:
        tk = body["top_k"]
        if isinstance(tk, bool) or not isinstance(tk, int) or tk < 0:
            raise APIError(400, "invalid_request_error", "'top_k' must be a non-negative integer", param="top_k")
    rng = t.plugin.manifest.sampling.temperature
    if not rng:
        return
    lo, hi = rng
    temp = body.get("temperature")
    if temp is None:
        body["temperature"] = lo  # a runner may default to 1.0 and reject it (df_server.py)
    elif not (lo <= temp <= hi):
        what = "greedy only (temperature 0)" if hi == 0 else f"temperature {lo}-{hi}"
        if policy == "reject":
            raise APIError(400, "invalid_request_error", f"model '{t.name}' supports {what}; got temperature {temp}",
                           param="temperature")
        body["temperature"] = min(max(temp, lo), hi)
        warnings.append(f"temperature {temp} forced to {body['temperature']} ({t.name} is {what})")
    if hi == 0:
        for k in ("top_p", "top_k"):
            if k in body:
                val = body[k]
                if policy == "reject":
                    if k == "top_p" and val not in (None, 1, 1.0):
                        raise APIError(400, "invalid_request_error",
                                       f"model '{t.name}' is greedy only; {k} is not supported", param=k)
                    if k == "top_k" and val not in (None, 0, 1):
                        raise APIError(400, "invalid_request_error",
                                       f"model '{t.name}' is greedy only; {k} is not supported", param=k)
                body.pop(k)
                if val is not None:
                    warnings.append(f"{k} ignored (greedy only)")


def cap_tokens(body: dict, t: Target, field: str = "max_tokens") -> None:
    if field in body and body[field] is not None:
        val = body[field]
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise APIError(400, "invalid_request_error", f"'{field}' must be a positive integer", param=field)
        topo = t.instance.topology
        cap = topo.max_output_tokens or topo.context
        if cap and val > cap:
            body[field] = cap


# ---------------------------------------------------------------------------------------------------- chat
async def chat_completions(request: Request, p: Principal = Depends(get_principal)):
    body = await json_body(request)
    model = require(body, "model", str)
    msgs = require(body, "messages", list)
    g = gw(request)
    route_tools = None if body.get("tool_choice") == "none" else body.get("tools")
    route_info = Gateway.context_route_info(msgs, tools=route_tools)
    est_tokens = int(route_info["est_tokens"])
    t = await g.resolve(model, p, "chat", "POST /v1/chat/completions",
                        prefix_key=route_info["conv_key"], route_info=route_info)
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
        async with g.slot(inst, est_tokens=est_tokens):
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

    await g.acquire(inst, est_tokens=est_tokens)
    try:
        req = g.http.build_request("POST", inst.base_url + "/v1/chat/completions", json=body)
        resp = await g.http.send(req, stream=True)
    except Exception:
        g.release(inst, est_tokens=est_tokens)
        raise
    if resp.status_code >= 400:
        await resp.aread()
        await resp.aclose()
        g.release(inst, est_tokens=est_tokens)
        raise g.runner_error(resp)

    async def gen():
        parser = StreamParser() if parse_tools else None
        tool_index = 0
        meta: dict[str, Any] = {}
        try:
            async for line in resp.aiter_lines():
                if await request.is_disconnected():
                    break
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
            g.release(inst, est_tokens=est_tokens)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=warn_headers(warnings))


def _chunk(meta: dict, model: str, delta: dict, fin: str | None) -> str:
    return "data: " + json.dumps({"id": meta.get("id", "chatcmpl-x"), "object": "chat.completion.chunk",
                                  "created": meta.get("created", int(time.time())), "model": model,
                                  "choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}) + "\n\n"


async def completions(request: Request, p: Principal = Depends(get_principal)):
    body = await json_body(request)
    model = require(body, "model", str)
    g = gw(request)
    prompt = body.get("prompt", "")
    prompt_text = prompt if isinstance(prompt, str) else json.dumps(prompt)
    est_tokens = max(1, len(prompt_text) // 4)
    t = await g.resolve(model, p, "chat", "POST /v1/completions")
    warnings: list[str] = []
    apply_sampling(body, t, model_settings(g.core.db, t.name)["sampling_policy_openai"], warnings)
    cap_tokens(body, t)
    body["model"] = t.name
    inst = t.instance
    if not body.get("stream"):
        async with g.slot(inst, est_tokens=est_tokens):
            resp = await g.post_json(inst, "/v1/completions", body)
        if resp.status_code >= 400:
            raise g.runner_error(resp)
        data = resp.json()
        data["model"] = t.name
        return JSONResponse(data, headers=warn_headers(warnings))

    await g.acquire(inst, est_tokens=est_tokens)
    try:
        req = g.http.build_request("POST", inst.base_url + "/v1/completions", json=body)
        resp = await g.http.send(req, stream=True)
    except Exception:
        g.release(inst, est_tokens=est_tokens)
        raise
    if resp.status_code >= 400:
        await resp.aread()
        await resp.aclose()
        g.release(inst, est_tokens=est_tokens)
        raise g.runner_error(resp)

    async def gen():
        try:
            async for line in resp.aiter_lines():
                if await request.is_disconnected():
                    break
                if not line.startswith("data: "):
                    continue
                payload = line[6:]
                if payload.strip() == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                    if isinstance(chunk, dict):
                        chunk["model"] = t.name
                    yield "data: " + json.dumps(chunk) + "\n\n"
                except ValueError:
                    yield line + "\n\n"
            yield "data: [DONE]\n\n"
        except Exception as e:  # noqa: BLE001
            yield "data: " + json.dumps({"error": {"message": f"runner stream failed: {type(e).__name__}",
                                                   "type": "server_error"}}) + "\n\n"
        finally:
            await resp.aclose()
            g.release(inst, est_tokens=est_tokens)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=warn_headers(warnings))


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
    content = await _read_upload_limited(up)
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
def _save_image_outputs(data: dict, g: Gateway, base: str, fmt: str, *, model: str = "", prompt: str = "",
                        plugin_id: str = "", seed: Any = None, principal: str | None = None,
                        kind: str = "image") -> dict:
    from .provenance import apply_provenance, embed_png_provenance, record_output
    out = g.core.settings.outputs_dir / "images"
    out.mkdir(parents=True, exist_ok=True)
    for idx, d in enumerate(data.get("data", [])):
        b = d.get("b64_json")
        if not b:
            continue
        raw = base64.b64decode(b)
        meta = {
            "ai_generated": True,
            "model": model,
            "plugin": plugin_id,
            "kind": kind,
            "prompt": d.get("revised_prompt") or prompt,
            "seed": seed,
            "index": idx,
            "created": time.time(),
        }
        stamped = embed_png_provenance(raw, meta)
        out_id = f"img_{uuid.uuid4().hex[:12]}"
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{out_id}.png"
        out_path = out / name
        apply_provenance(out_path, raw, "image/png", meta)
        record_output(
            g.core.db,
            out_id=out_id,
            kind=kind,
            model=model,
            prompt=str(meta["prompt"]),
            path=out_path,
            mime="image/png",
            metadata=meta,
            principal=principal,
        )
        d["url"] = f"{base}/outputs/images/{name}"
        d["output_id"] = out_id
        if fmt == "url":
            d.pop("b64_json", None)
        else:
            d["b64_json"] = base64.b64encode(stamped).decode("ascii")
    return data


def _require_write(p: Principal) -> None:
    if not p.can_write:
        raise APIError(403, "permission_error", "viewer role is read-only")


def _strip_internal_job_keys(obj: Any) -> Any:
    """Defense-in-depth: strip client-supplied keys starting with '_' or ending with '_path'."""
    if isinstance(obj, dict):
        return {
            k: _strip_internal_job_keys(v)
            for k, v in obj.items()
            if not (isinstance(k, str) and (k.startswith("_") or k.lower().endswith("_path")))
        }
    if isinstance(obj, list):
        return [_strip_internal_job_keys(x) for x in obj]
    return obj


async def images(request: Request, p: Principal = Depends(get_principal)):
    _require_write(p)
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
    base = str(request.base_url).rstrip("/")
    extra = body.get("extra") or {}
    return JSONResponse(_save_image_outputs(
        resp.json(), g, base, fmt, model=t.name, prompt=body.get("prompt", ""),
        plugin_id=t.plugin.id, seed=extra.get("seed", body.get("seed")), principal=p.owner_id, kind="image",
    ))


async def image_edits(request: Request, p: Principal = Depends(get_principal)):
    _require_write(p)
    ct = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in ct:
        form = await request.form()
        body: dict[str, Any] = {}
        images_b64: list[str] = []
        for k, v in form.multi_items():
            if hasattr(v, "read"):
                raw = await _read_upload_limited(v)
                if k in ("image", "image[]", "images"):
                    images_b64.append(base64.b64encode(raw).decode("ascii"))
                elif k == "mask":
                    body["mask"] = base64.b64encode(raw).decode("ascii")
            else:
                body[k] = v
        if images_b64:
            body["images"] = images_b64
            if len(images_b64) == 1:
                body["image"] = images_b64[0]
        if "extra" in body and isinstance(body["extra"], str):
            try:
                body["extra"] = json.loads(body["extra"])
            except ValueError:
                pass
        for int_key in ("n", "seed", "steps"):
            if int_key in body and isinstance(body[int_key], str) and body[int_key].lstrip("-").isdigit():
                body[int_key] = int(body[int_key])
    else:
        body = await json_body(request)
    require(body, "prompt", str)
    g = gw(request)
    t = await g.resolve(require(body, "model", str), p, "image", "POST /v1/images/edits")
    fmt = body.get("response_format") or "url"
    body["model"] = t.name
    body["response_format"] = "b64_json"
    async with g.slot(t.instance):
        resp = await g.post_json(t.instance, "/v1/images/edits", body)
    if resp.status_code >= 400:
        raise g.runner_error(resp)
    base = str(request.base_url).rstrip("/")
    extra = body.get("extra") or {}
    return JSONResponse(_save_image_outputs(
        resp.json(), g, base, fmt, model=t.name, prompt=body.get("prompt", ""),
        plugin_id=t.plugin.id, seed=extra.get("seed", body.get("seed")), principal=p.owner_id, kind="image_edit",
    ))


# ---------------------------------------------------------------------------------------------------- video & music jobs
async def _submit_job(kind: str, request: Request, p: Principal):
    _require_write(p)
    ct = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in ct:
        form = await request.form()
        body: dict[str, Any] = {}
        refs_b64: list[str] = []
        for k, v in form.multi_items():
            if hasattr(v, "read"):
                raw = await _read_upload_limited(v)
                b64 = base64.b64encode(raw).decode("ascii")
                if k in ("refs", "images", "image[]", "ref", "input_images"):
                    refs_b64.append(b64)
                else:
                    body[k] = b64
            else:
                body[k] = v
        if refs_b64:
            body["refs"] = refs_b64
        for int_key in ("frames", "fps", "seed", "steps", "ref_resolution"):
            if int_key in body and isinstance(body[int_key], str) and body[int_key].lstrip("-").isdigit():
                body[int_key] = int(body[int_key])
        if "duration_s" in body and isinstance(body["duration_s"], str):
            try:
                body["duration_s"] = float(body["duration_s"])
            except ValueError:
                pass
    else:
        body = await json_body(request)
    body = _strip_internal_job_keys(body)
    model = require(body, "model", str)
    route = "POST /v1/videos" if kind == "video" else "POST /v1/audio/music"
    if kind == "video":
        task = body.get("task") or body.get("mode") or "t2v"
        if task != "upscale" and not body.get("input_video") and not body.get("prompt"):
            raise APIError(400, "invalid_request_error", "'prompt' is required", param="prompt")
    else:
        if not body.get("caption") and not body.get("prompt") and not body.get("lyrics"):
            raise APIError(400, "invalid_request_error", "'caption' or 'lyrics' is required", param="caption")
    g = gw(request)
    t = await g.resolve(model, p, kind, route)
    body["model"] = t.name
    base = str(request.base_url).rstrip("/")
    job = g.core.jobs.submit(kind, t.name, body, t, p.owner_id, base)
    return JSONResponse(job, status_code=202)


def _check_job_access(job: dict | None, kind: str, job_id: str, p: Principal) -> dict:
    if not job:
        raise APIError(404, "not_found_error", f"{kind} job '{job_id}' not found")
    if not p.is_admin:
        if job.get("principal") != p.owner_id:
            raise APIError(403, "permission_error", f"not allowed to access {kind} job '{job_id}'")
        if not p.allows_model(job["model"], kind):
            raise APIError(403, "permission_error", f"this API key is not allowed to use model '{job['model']}'")
    return job


async def create_video(request: Request, p: Principal = Depends(get_principal)):
    return await _submit_job("video", request, p)


async def list_videos(request: Request, limit: int = 50, p: Principal = Depends(get_principal)):
    rows = gw(request).core.jobs.list("video", limit=min(max(1, limit), 200),
                                      principal=None if p.is_admin else p.owner_id)
    if not p.is_admin:
        rows = [j for j in rows if p.allows_model(j["model"], "video")]
    return {"object": "list", "data": rows}


async def get_video(job_id: str, request: Request, p: Principal = Depends(get_principal)):
    job = gw(request).core.jobs.get(job_id, "video")
    return _check_job_access(job, "video", job_id, p)


async def delete_video(job_id: str, request: Request, p: Principal = Depends(get_principal)):
    _require_write(p)
    job = gw(request).core.jobs.get(job_id, "video")
    _check_job_access(job, "video", job_id, p)
    return gw(request).core.jobs.cancel(job_id, "video")


async def create_music(request: Request, p: Principal = Depends(get_principal)):
    return await _submit_job("music", request, p)


async def list_music(request: Request, limit: int = 50, p: Principal = Depends(get_principal)):
    rows = gw(request).core.jobs.list("music", limit=min(max(1, limit), 200),
                                      principal=None if p.is_admin else p.owner_id)
    if not p.is_admin:
        rows = [j for j in rows if p.allows_model(j["model"], "music")]
    return {"object": "list", "data": rows}


async def get_music(job_id: str, request: Request, p: Principal = Depends(get_principal)):
    job = gw(request).core.jobs.get(job_id, "music")
    return _check_job_access(job, "music", job_id, p)


async def delete_music(job_id: str, request: Request, p: Principal = Depends(get_principal)):
    _require_write(p)
    job = gw(request).core.jobs.get(job_id, "music")
    _check_job_access(job, "music", job_id, p)
    return gw(request).core.jobs.cancel(job_id, "music")


async def outputs(kind: str, name: str, request: Request, p: Principal = Depends(get_principal)):
    from pathlib import Path
    from fastapi.responses import FileResponse
    if (
        kind not in ("images", "audio", "video")
        or "/" in name
        or "\\" in name
        or ".." in name
        or name.startswith(".")
        or name.endswith(".meta.json")
    ):
        raise APIError(404, "not_found_error", "not found")
    sub_dir = (request.app.state.settings.outputs_dir / kind).resolve()
    f = (sub_dir / name).resolve()
    if not f.is_relative_to(sub_dir) or not f.is_file():
        raise APIError(404, "not_found_error", "not found")
    if not p.is_admin:
        db = request.app.state.db
        raw_path = str(request.app.state.settings.outputs_dir / kind / name)
        res_path = str(f)
        row = db.one(
            "SELECT principal FROM outputs WHERE path IN (?, ?) OR poster_path IN (?, ?) LIMIT 1",
            (raw_path, res_path, raw_path, res_path),
        )
        if not row:
            # Fallback: scan matching basename only if path formatting differed (e.g., symlinked data_dir)
            for cand in db.all("SELECT path, poster_path, principal FROM outputs"):
                for cp in (cand["path"], cand["poster_path"]):
                    if cp and Path(cp).resolve() == f:
                        row = cand
                        break
                if row:
                    break
        if not row:
            raise APIError(404, "not_found_error", "not found")
        if row["principal"] != p.owner_id:
            raise APIError(403, "permission_error", "not allowed to access this output")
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
    ("POST", "/v1/images/edits", image_edits),
    ("POST", "/v1/videos", create_video),
    ("GET", "/v1/videos", list_videos),
    ("GET", "/v1/videos/{job_id}", get_video),
    ("DELETE", "/v1/videos/{job_id}", delete_video),
    ("POST", "/v1/audio/music", create_music),
    ("GET", "/v1/audio/music", list_music),
    ("GET", "/v1/audio/music/{job_id}", get_music),
    ("DELETE", "/v1/audio/music/{job_id}", delete_music),
]
MODEL_ROUTES = [
    ("GET", "/v1/models", openai_models),
    ("GET", "/v1/models/{model_id:path}", openai_model_get),
]
