"""Messages-API-compatible front-end (plan section 5b) and the Anthropic-shaped model listing (section 5c).

It translates into the same internal OpenAI-style chat request and the same per-instance queue as the OpenAI side.
The response's ``model`` always names the local model. What can't be mapped is rejected (400) or ignored with a
``moatgate-warning`` header, as listed in the plan.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..auth import Principal, get_principal
from ..errors import APIError
from .openai_api import apply_sampling, cap_tokens, json_body, require, warn_headers
from .router import Gateway, Target, model_settings
from .toolparse import StopWatcher, StreamParser, parse_text

KNOWN_VERSIONS = {"2023-06-01", "2023-01-01", "2026-10-21"}
REJECT_BLOCKS = {"document", "search_result", "container_upload"}
REJECT_FIELDS = {"output_config.format": "structured outputs need constrained decoding, which no runner offers yet"}
IGNORED_FIELDS = ("container", "context_management", "fallbacks", "speed", "inference_geo", "service_tier",
                  "metadata", "mcp_servers")
REJECTED_SILENT_CHANGE = ("thread",)  # ignoring these would change results silently


def gw(request: Request) -> Gateway:
    return request.app.state.core.gateway


def check_headers(request: Request, warnings: list[str]) -> None:
    v = request.headers.get("anthropic-version")
    if not v:
        raise APIError(400, "invalid_request_error", "anthropic-version header is required")
    if v not in KNOWN_VERSIONS:
        warnings.append(f"unknown anthropic-version '{v}' accepted")
    beta = request.headers.get("anthropic-beta")
    if beta:
        warnings.append(f"anthropic-beta ignored: {beta}")


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def to_openai(body: dict, t: Target, warnings: list[str]) -> tuple[dict, dict]:
    """Messages request -> internal chat request. Returns (request, context)."""
    stops = body.get("stop_sequences")
    if stops is not None and (not isinstance(stops, list) or not all(isinstance(s, str) for s in stops)):
        raise APIError(400, "invalid_request_error", "'stop_sequences' must be a list of strings", param="stop_sequences")
    ctx: dict[str, Any] = {"thinking": False, "parse_tools": False, "stops": stops or []}
    m = t.plugin.manifest
    msgs: list[dict] = []
    sys_ = body.get("system")
    if sys_ is not None:
        if isinstance(sys_, list):
            for idx_s, b in enumerate(sys_):
                if not isinstance(b, dict) or b.get("type") != "text":
                    raise APIError(400, "invalid_request_error", f"system.{idx_s} must be a text block", param="system")
        elif not isinstance(sys_, str):
            raise APIError(400, "invalid_request_error", "'system' must be a string or list of text blocks", param="system")
        if sys_:
            msgs.append({"role": "system", "content": _text_of(sys_)})
    raw_msgs = body.get("messages")
    if not isinstance(raw_msgs, list):
        raise APIError(400, "invalid_request_error", "'messages' must be a list", param="messages")
    for i, msg in enumerate(raw_msgs):
        if not isinstance(msg, dict):
            raise APIError(400, "invalid_request_error", f"messages.{i} must be an object", param="messages")
        role = msg.get("role")
        content = msg.get("content")
        if role == "system":
            msgs.append({"role": "system", "content": _text_of(content)})
            continue
        if role not in ("user", "assistant"):
            raise APIError(400, "invalid_request_error", f"messages.{i}.role: unexpected role '{role}'")
        if isinstance(content, str):
            msgs.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            raise APIError(400, "invalid_request_error", f"messages.{i}.content must be a string or a list")
        texts: list[str] = []
        tool_calls: list[dict] = []
        reasoning: list[str] = []
        for j, b in enumerate(content):
            if not isinstance(b, dict):
                raise APIError(400, "invalid_request_error", f"messages.{i}.content.{j} must be an object")
            typ = b.get("type")
            if typ == "text":
                texts.append(str(b.get("text", "")))
            elif typ == "image":
                if not m.vision:
                    raise APIError(400, "invalid_request_error", f"messages.{i}.content.{j}: model '{t.name}' is "
                                                                 "text-only (no image input)")
                raise APIError(400, "invalid_request_error", "image input is not wired up yet")
            elif typ in REJECT_BLOCKS:
                raise APIError(400, "invalid_request_error", f"messages.{i}.content.{j}: '{typ}' blocks are not "
                                                             "supported by Moatgate")
            elif typ == "tool_use":
                tool_calls.append({"id": b.get("id"), "type": "function", "function": {
                    "name": b.get("name"), "arguments": json.dumps(b.get("input", {}))}})
            elif typ == "tool_result":
                if texts:
                    msgs.append({"role": role, "content": "".join(texts)})
                    texts = []
                out = _text_of(b.get("content")) if not isinstance(b.get("content"), str) else b["content"]
                msgs.append({"role": "tool", "tool_call_id": b.get("tool_use_id"),
                             "content": ("Error: " if b.get("is_error") else "") + (out or "")})
            elif typ in ("thinking", "redacted_thinking"):
                if typ == "thinking":
                    reasoning.append(str(b.get("thinking", "")))
            else:
                raise APIError(400, "invalid_request_error", f"messages.{i}.content.{j}: unknown block type '{typ}'")
        if texts or tool_calls or (role == "assistant" and reasoning):
            om: dict[str, Any] = {"role": role, "content": "".join(texts)}
            if tool_calls:
                om["tool_calls"] = tool_calls
            if reasoning:
                om["reasoning_content"] = "".join(reasoning)
            msgs.append(om)
    req: dict[str, Any] = {"model": t.name, "messages": msgs, "max_tokens": body["max_tokens"]}
    for k in ("temperature", "top_p", "top_k"):
        if k in body:
            req[k] = body[k]
    tools = body.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            raise APIError(400, "invalid_request_error", "'tools' must be a list", param="tools")
        oa_tools = []
        for idx_t, tl in enumerate(tools):
            if not isinstance(tl, dict):
                raise APIError(400, "invalid_request_error", f"tools.{idx_t} must be an object", param="tools")
            if "input_schema" not in tl:
                raise APIError(400, "invalid_request_error", f"tool '{tl.get('name', tl.get('type'))}': server tools "
                                                             "and schema-less Anthropic-defined tools are not supported")
            if not isinstance(tl.get("name"), str) or not tl["name"]:
                raise APIError(400, "invalid_request_error", f"tools.{idx_t}.name must be a string", param="tools")
            if tl.get("strict"):
                warnings.append(f"tool '{tl['name']}': strict is best effort (no constrained decoding)")
            oa_tools.append({"type": "function", "function": {"name": tl["name"], "description":
                                                              tl.get("description", ""),
                                                              "parameters": tl["input_schema"]}})
        if oa_tools:
            req["tools"] = oa_tools
            ctx["parse_tools"] = m.tool_parser != "none"
    tc = body.get("tool_choice")
    if tc is not None and not isinstance(tc, dict):
        raise APIError(400, "invalid_request_error", "'tool_choice' must be an object", param="tool_choice")
    tc = tc or {}
    if tc.get("type") == "none":
        ctx["parse_tools"] = False
    elif tc.get("type") in ("any", "tool"):
        if tc.get("type") == "tool" and not tc.get("name"):
            raise APIError(400, "invalid_request_error", "tool_choice.name is required when type is 'tool'", param="tool_choice")
        need = f"the tool '{tc['name']}'" if tc.get("type") == "tool" else "one of the tools"
        msgs.insert(0, {"role": "system", "content": f"You must call {need} in this reply."})
        warnings.append("tool_choice any/tool is best effort (instruction only, no forced decoding)")
    if tc.get("disable_parallel_tool_use"):
        warnings.append("disable_parallel_tool_use is best effort")
    th = body.get("thinking")
    if th is not None and not isinstance(th, dict):
        raise APIError(400, "invalid_request_error", "'thinking' must be an object", param="thinking")
    th = th or {}
    oc = body.get("output_config")
    if oc is not None and not isinstance(oc, dict):
        raise APIError(400, "invalid_request_error", "'output_config' must be an object", param="output_config")
    oc = oc or {}
    effort = oc.get("effort")
    # Thinking is on only when the client asks for it (Anthropic semantics): ``output_config.effort`` alone tunes
    # how much the model spends, it does not turn thinking on (Claude Code sends effort even with thinking off).
    if th.get("type") in ("enabled", "adaptive", "between_tools"):
        ctx["thinking"] = True
    if effort == "low":
        ctx["thinking"] = False
    if th or effort:
        req["chat_template_kwargs"] = {"enable_thinking": ctx["thinking"]}
        if th.get("budget_tokens"):
            warnings.append("thinking.budget_tokens ignored")
    if oc.get("format"):
        raise APIError(400, "invalid_request_error", REJECT_FIELDS["output_config.format"])
    for f in IGNORED_FIELDS:
        if f in body and f != "metadata":
            warnings.append(f"'{f}' ignored")
    for f in REJECTED_SILENT_CHANGE:
        if f in body:
            raise APIError(400, "invalid_request_error", f"'{f}' is not supported (ignoring it would change results)")
    return req, ctx


def _usage(u: dict | None) -> dict:
    u = u or {}
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
    return {"input_tokens": u.get("prompt_tokens", 0), "output_tokens": u.get("completion_tokens", 0),
            "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0}


def _msg_id() -> str:
    return "msg_" + uuid.uuid4().hex[:24]


def _tool_id() -> str:
    return "toolu_" + uuid.uuid4().hex[:24]


async def messages(request: Request, p: Principal = Depends(get_principal)):
    warnings: list[str] = []
    check_headers(request, warnings)
    body = await json_body(request)
    model = require(body, "model", str)
    require(body, "messages", list)
    mt = require(body, "max_tokens", int)
    if isinstance(mt, bool) or mt < 1:
        raise APIError(400, "invalid_request_error", "max_tokens must be at least 1", param="max_tokens")
    g = gw(request)
    tc_raw = body.get("tool_choice")
    route_tools = None if (isinstance(tc_raw, dict) and tc_raw.get("type") == "none") else body.get("tools")
    route_info = Gateway.context_route_info(body.get("messages"), body.get("system"), tools=route_tools)
    est_tokens = int(route_info["est_tokens"])
    t = await g.resolve(model, p, "chat", "POST /v1/messages",
                        prefix_key=route_info["conv_key"], route_info=route_info)
    req, ctx = to_openai(body, t, warnings)
    apply_sampling(req, t, model_settings(g.core.db, t.name)["sampling_policy_anthropic"], warnings)
    cap_tokens(req, t)
    inst = t.instance
    if not body.get("stream"):
        async with g.slot(inst, est_tokens=est_tokens):
            resp = await g.post_json(inst, "/v1/chat/completions", req)
        if resp.status_code >= 400:
            raise g.runner_error(resp)
        return JSONResponse(from_openai(resp.json(), t, ctx), headers=warn_headers(warnings))

    req["stream"] = True
    req["stream_options"] = {"include_usage": True}
    await g.acquire(inst, est_tokens=est_tokens)
    return StreamingResponse(stream_messages(g, t, req, ctx, request=request, est_tokens=est_tokens),
                             media_type="text/event-stream",
                             headers={**warn_headers(warnings), "cache-control": "no-cache"})


def from_openai(data: dict, t: Target, ctx: dict) -> dict:
    ch = (data.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    blocks: list[dict] = []
    if ctx["thinking"] and msg.get("reasoning_content"):
        blocks.append({"type": "thinking", "thinking": msg["reasoning_content"], "signature": ""})
    sw = StopWatcher(ctx["stops"])
    text = sw.feed(msg.get("content") or "") + sw.finish()
    calls = []
    if ctx["parse_tools"]:
        text, calls = parse_text(text)
    if text:
        blocks.append({"type": "text", "text": text})
    for c in calls:
        blocks.append({"type": "tool_use", "id": _tool_id(), "name": c.name, "input": c.arguments})
    for tc in msg.get("tool_calls") or []:  # a runner that parses tool calls itself
        fn = tc.get("function", {})
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {"_raw": fn.get("arguments")}
        blocks.append({"type": "tool_use", "id": _tool_id(), "name": fn.get("name"), "input": args})
    has_tool = any(b["type"] == "tool_use" for b in blocks)
    if sw.hit is not None:
        stop = "stop_sequence"
    elif has_tool:
        stop = "tool_use"
    elif ch.get("finish_reason") == "length":
        stop = "max_tokens"
    else:
        stop = "end_turn"
    return {"id": _msg_id(), "type": "message", "role": "assistant", "content": blocks, "model": t.name,
            "stop_reason": stop, "stop_sequence": sw.hit, "usage": _usage(data.get("usage"))}


def _ev(typ: str, data: dict) -> str:
    return f"event: {typ}\ndata: {json.dumps({'type': typ, **data})}\n\n"


async def stream_messages(g: Gateway, t: Target, req: dict, ctx: dict, request: Request | None = None,
                          est_tokens: int = 0):
    """Messages SSE order: message_start, (content_block_start, *_delta, content_block_stop)*, message_delta,
    message_stop; ping events while the local prefill runs (a 32k prompt takes seconds to the first token)."""
    inst = t.instance
    q: asyncio.Queue = asyncio.Queue()
    resp_holder: dict = {}

    async def pump():
        try:
            r = await g.http.send(g.http.build_request("POST", inst.base_url + "/v1/chat/completions", json=req),
                                  stream=True)
            resp_holder["r"] = r
            if r.status_code >= 400:
                await r.aread()
                await q.put(("error", g.runner_error(r)))
                return
            async for line in r.aiter_lines():
                if request is not None and await request.is_disconnected():
                    break
                await q.put(("line", line))
        except Exception as e:  # noqa: BLE001
            await q.put(("error", APIError(502, "api_error", f"runner stream failed: {type(e).__name__}")))
        finally:
            await q.put(("end", None))

    task = asyncio.create_task(pump())
    state = {"idx": -1, "cur": None}
    out_tokens = 0
    usage: dict = {}
    finish = None
    sw = StopWatcher(ctx["stops"])
    parser = StreamParser() if ctx["parse_tools"] else None
    tool_used = False
    native_tools: dict[int, int] = {}  # runner-native delta.tool_calls index -> content block index

    def open_block(kind: str, block: dict) -> list[str]:
        evs = close_block()
        state["idx"] += 1
        state["cur"] = kind
        return evs + [_ev("content_block_start", {"index": state["idx"], "content_block": block})]

    def close_block() -> list[str]:
        if state["cur"] is None:
            return []
        state["cur"] = None
        return [_ev("content_block_stop", {"index": state["idx"]})]

    def text_events(pieces: list[tuple[str, Any]]) -> list[str]:
        nonlocal tool_used
        evs: list[str] = []
        for kind, val in pieces:
            if kind == "text":
                if not val:
                    continue
                if state["cur"] != "text":
                    evs += open_block("text", {"type": "text", "text": ""})
                evs.append(_ev("content_block_delta", {"index": state["idx"], "delta": {"type": "text_delta",
                                                                                         "text": val}}))
            else:
                tool_used = True
                evs += open_block("tool_use", {"type": "tool_use", "id": _tool_id(), "name": val.name, "input": {}})
                evs.append(_ev("content_block_delta", {"index": state["idx"], "delta": {
                    "type": "input_json_delta", "partial_json": json.dumps(val.arguments)}}))
                evs += close_block()
        return evs

    try:
        yield _ev("message_start", {"message": {"id": _msg_id(), "type": "message", "role": "assistant",
                                                "content": [], "model": t.name, "stop_reason": None,
                                                "stop_sequence": None, "usage": {"input_tokens": 0,
                                                                                 "output_tokens": 0}}})
        yield _ev("ping", {})
        done = False
        while not done:
            if request is not None and await request.is_disconnected():
                return
            try:
                kind, val = await asyncio.wait_for(q.get(), 10.0)
            except asyncio.TimeoutError:
                if request is not None and await request.is_disconnected():
                    return
                yield _ev("ping", {})
                continue
            if kind == "end":
                break
            if kind == "error":
                yield _ev("error", {"error": {"type": val.type, "message": val.message}})
                return
            if not val.startswith("data: "):
                continue
            payload = val[6:].strip()
            if payload == "[DONE]":
                break
            chunk = json.loads(payload)
            if chunk.get("usage"):
                usage = chunk["usage"]
            for ch in chunk.get("choices", []):
                d = ch.get("delta", {})
                if d.get("reasoning_content") and ctx["thinking"]:
                    if state["cur"] != "thinking":
                        for e in open_block("thinking", {"type": "thinking", "thinking": "", "signature": ""}):
                            yield e
                    yield _ev("content_block_delta", {"index": state["idx"], "delta": {
                        "type": "thinking_delta", "thinking": d["reasoning_content"]}})
                if d.get("content"):
                    out_tokens += 1
                    txt = sw.feed(d["content"])
                    pieces = parser.feed(txt) if parser else [("text", txt)]
                    for e in text_events(pieces):
                        yield e
                    if sw.hit is not None:
                        done = True  # stop sequence: stop reading (the runner is told by the closed connection)
                        break
                for tcd in d.get("tool_calls") or []:  # a runner that parses tool calls itself
                    if not isinstance(tcd, dict):
                        continue
                    fn = tcd.get("function") or {}
                    ti = int(tcd.get("index", len(native_tools)))
                    if ti in native_tools:
                        if native_tools[ti] != state["idx"] or state["cur"] != "tool_use":
                            continue  # late fragment for an already-closed block
                    else:
                        tool_used = True
                        for e in open_block("tool_use", {"type": "tool_use", "id": _tool_id(),
                                                         "name": fn.get("name") or "", "input": {}}):
                            yield e
                        native_tools[ti] = state["idx"]
                    if fn.get("arguments"):
                        yield _ev("content_block_delta", {"index": state["idx"], "delta": {
                            "type": "input_json_delta", "partial_json": fn["arguments"]}})
                if ch.get("finish_reason"):
                    finish = ch["finish_reason"]
        tail = sw.finish()
        pieces = (parser.feed(tail) if parser else [("text", tail)]) if tail else []
        if parser:
            pieces += parser.finish()
        for e in text_events(pieces):
            yield e
        for e in close_block():
            yield e
        if sw.hit is not None:
            stop = "stop_sequence"
        elif tool_used:
            stop = "tool_use"
        elif finish == "length":
            stop = "max_tokens"
        else:
            stop = "end_turn"
        u = _usage(usage)
        yield _ev("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": sw.hit},
                                    "usage": {"output_tokens": u["output_tokens"] or out_tokens,
                                              "input_tokens": u["input_tokens"],
                                              "cache_read_input_tokens": u["cache_read_input_tokens"]}})
        yield _ev("message_stop", {})
    finally:
        task.cancel()
        r = resp_holder.get("r")
        if r is not None:
            await r.aclose()
        g.release(inst, est_tokens=est_tokens)


async def count_tokens(request: Request, p: Principal = Depends(get_principal)):
    """Exact for the local tokenizer (rendered by the runner's /tokenize); it won't match Claude's counts."""
    warnings: list[str] = []
    check_headers(request, warnings)
    body = await json_body(request)
    model = require(body, "model", str)
    require(body, "messages", list)
    body.setdefault("max_tokens", 1)
    g = gw(request)
    t = await g.resolve(model, p, "chat", "POST /v1/messages")
    req, _ = to_openai(body, t, warnings)
    async with g.slot(t.instance):
        resp = await g.post_json(t.instance, "/tokenize", {"messages": req["messages"], "tools": req.get("tools")})
    if resp.status_code >= 400:
        raise g.runner_error(resp)
    return JSONResponse({"input_tokens": int(resp.json().get("count", 0))}, headers=warn_headers(warnings))


# ---------------------------------------------------------------------------------------------------- models
def anthropic_model(g: Gateway, name: str) -> dict:
    pl = g.core.registry.by_model(name)
    insts = [i for i in g.core.controller.instances_for_model(name) if i.state == "ready"]
    topo = insts[0].topology if insts else None
    created = datetime.fromtimestamp(g.core.registry.created(name), tz=timezone.utc)
    disp = pl.manifest.display_name + (f" ({topo.name})" if topo else "")
    obj = {"type": "model", "id": name, "display_name": disp,
           "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ")}
    if topo and topo.context:
        obj["max_input_tokens"] = topo.context
        obj["max_tokens"] = topo.max_output_tokens or topo.context
    obj["capabilities"] = {"image_input": pl.manifest.vision, "pdf_input": False}
    return obj


def _sorted_models(g: Gateway, p: Principal) -> list[dict]:
    objs = [anthropic_model(g, n) for n in g.listable_names(p, modality="chat")]
    objs.sort(key=lambda o: o["id"])
    objs.sort(key=lambda o: o["created_at"], reverse=True)  # newest first, ties by id
    return objs


async def anthropic_models(request: Request, p: Principal = Depends(get_principal), limit: int = 20,
                           after_id: str | None = None, before_id: str | None = None):
    if after_id and before_id:
        raise APIError(400, "invalid_request_error", "send after_id or before_id, not both")
    if not 1 <= limit <= 1000:
        raise APIError(400, "invalid_request_error", "limit must be between 1 and 1000")
    objs = _sorted_models(gw(request), p)
    ids = [o["id"] for o in objs]
    if after_id is not None:
        if after_id not in ids:
            raise APIError(400, "invalid_request_error", f"after_id '{after_id}' is not a listed model")
        i = ids.index(after_id) + 1
        page, has_more = objs[i:i + limit], i + limit < len(objs)
    elif before_id is not None:
        if before_id not in ids:
            raise APIError(400, "invalid_request_error", f"before_id '{before_id}' is not a listed model")
        i = ids.index(before_id)
        start = max(0, i - limit)
        page, has_more = objs[start:i], start > 0
    else:
        page, has_more = objs[:limit], limit < len(objs)
    return {"data": page, "has_more": has_more, "first_id": page[0]["id"] if page else None,
            "last_id": page[-1]["id"] if page else None}


async def anthropic_model_get(model_id: str, request: Request, p: Principal = Depends(get_principal)):
    g = gw(request)
    try:
        name, pl = g.lookup(model_id, p)
    except APIError as e:
        if e.status == 404:
            raise APIError(404, "not_found_error", f"model '{model_id}' not found")
        raise
    if pl.manifest.modality != "chat" or name not in g.listable_names(p, modality="chat"):
        raise APIError(404, "not_found_error", f"model '{model_id}' not found")
    return anthropic_model(g, name)


ROUTES = [
    ("POST", "/v1/messages", messages),
    ("POST", "/v1/messages/count_tokens", count_tokens),
]
MODEL_ROUTES = [
    ("GET", "/v1/models", anthropic_models),
    ("GET", "/v1/models/{model_id:path}", anthropic_model_get),
]
