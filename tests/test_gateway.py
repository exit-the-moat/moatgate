import json

import pytest

from moatgate.gateway.toolparse import StopWatcher, StreamParser, parse_text

from helpers import CHAT1, IMG1, STT, TTS1, apply, download_all

AV = {"anthropic-version": "2023-06-01"}


@pytest.fixture
def loaded(client, admin):
    download_all(client, admin)
    s = apply(client, admin, [CHAT1, IMG1, STT])
    assert s["state"] == "done", s["log"]
    return client


def test_toolparse_stream_and_holdback():
    p = StreamParser()
    out = []
    for piece in ["Hello <to", "ol_call>\n{\"name\": \"get_weather\", \"argu", "ments\": {\"city\": \"Bonn\"}}\n</tool",
                  "_call> bye"]:
        out += p.feed(piece)
    out += p.finish()
    kinds = [k for k, _ in out]
    assert kinds == ["text", "tool", "text"]
    assert out[1][1].name == "get_weather" and out[1][1].arguments == {"city": "Bonn"}
    text, calls = parse_text('a <tool_call>{"name": "x", "arguments": "{\\"k\\": 1}"}</tool_call>')
    assert text == "a" and calls[0].arguments == {"k": 1}
    xml_call = (
        '<think>let me check</think>\n<tool_call>\n<function=read_file>\n'
        '<parameter=path>\nsrc/main.py\n</parameter>\n'
        '<parameter=limit>\n42\n</parameter>\n'
        '</function>\n</tool_call>'
    )
    xt, xc = parse_text(xml_call)
    assert xt == "<think>let me check</think>" and len(xc) == 1
    assert xc[0].name == "read_file" and xc[0].arguments == {"path": "src/main.py", "limit": 42}
    px = StreamParser()
    xout = px.feed(xml_call[:28]) + px.feed(xml_call[28:]) + px.finish()
    assert any(k == "tool" and v.name == "read_file" and v.arguments["limit"] == 42 for k, v in xout)


def test_stopwatcher():
    w = StopWatcher(["STOP"])
    got = w.feed("abc ST") + w.feed("OP def")
    assert got == "abc " and w.hit == "STOP"


def test_openai_chat_nonstream_and_greedy_policy(loaded, admin):
    r = loaded.post("/v1/chat/completions", json={"model": "fakechat", "messages": [{"role": "user",
                                                                                     "content": "hi there"}]},
                    headers=admin)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["model"] == "fakechat" and "fake reply" in d["choices"][0]["message"]["content"]
    # greedy-only model: OpenAI default policy = reject with a clear 400
    r = loaded.post("/v1/chat/completions", json={"model": "fakechat", "temperature": 0.7,
                                                  "messages": [{"role": "user", "content": "x"}]}, headers=admin)
    assert r.status_code == 400 and r.json()["error"]["param"] == "temperature"
    loaded.put("/api/models/fakechat/settings", json={"sampling_policy_openai": "clamp"}, headers=admin)
    r = loaded.post("/v1/chat/completions", json={"model": "fakechat", "temperature": 0.7,
                                                  "messages": [{"role": "user", "content": "x"}]}, headers=admin)
    assert r.status_code == 200 and "forced to 0" in r.headers["moatgate-warning"]


def test_openai_chat_stream_and_tools(loaded, admin):
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {
        "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}]
    with loaded.stream("POST", "/openai/v1/chat/completions", headers=admin, json={
            "model": "fakechat", "stream": True, "tools": tools,
            "messages": [{"role": "user", "content": "use get_weather please"}]}) as r:
        lines = [x for x in r.iter_lines() if x.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    chunks = [json.loads(x[6:]) for x in lines[:-1]]
    calls = [c["choices"][0]["delta"]["tool_calls"][0] for c in chunks if c["choices"] and
             "tool_calls" in c["choices"][0]["delta"]]
    assert calls[0]["function"]["name"] == "get_weather"
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "fake"}
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
    assert "<tool_call>" not in text


def test_errors_unknown_not_loaded_wrong_modality(loaded, admin):
    r = loaded.post("/v1/chat/completions", json={"model": "nope", "messages": []}, headers=admin)
    assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"
    r = loaded.post("/v1/audio/speech", json={"model": "faketts", "input": "hi"}, headers=admin)
    assert r.status_code == 503 and "not loaded" in r.json()["error"]["message"]
    r = loaded.post("/v1/chat/completions", json={"model": "fakeimage", "messages": []}, headers=admin)
    assert r.status_code == 400
    r = loaded.post("/v1/messages", json={"model": "nope", "max_tokens": 5, "messages": []},
                    headers={**admin, **AV})
    assert r.status_code == 404 and r.json() == {"type": "error", "error": {
        "type": "not_found_error", "message": r.json()["error"]["message"]}}
    assert r.headers["request-id"]


def test_not_loaded_names_preset(loaded, admin):
    loaded.post("/api/plans", json={"name": "Voice", "assignments": [TTS1]}, headers=admin)
    r = loaded.post("/v1/audio/speech", json={"model": "faketts", "input": "hi"}, headers=admin)
    assert "Preset 'Voice' loads it" in r.json()["error"]["message"]


def test_queue_full_and_draining(loaded, admin):
    core = loaded.app.state.core
    inst = core.controller.instances_for_model("fakechat")[0]
    loaded.portal.call(inst.sem.acquire)          # one request "running"
    inst.waiting = inst.topology.queue_depth      # queue full
    body = {"model": "fakechat", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}
    r = loaded.post("/v1/chat/completions", json=body, headers=admin)
    assert r.status_code == 429 and "retry-after" in r.headers
    r = loaded.post("/v1/messages", json=body, headers={**admin, **AV})
    assert r.status_code == 529 and r.json()["error"]["type"] == "overloaded_error"
    inst.waiting = 0
    inst.sem.release()
    inst.accepting = False
    r = loaded.post("/v1/chat/completions", json=body, headers=admin)
    assert r.status_code == 503 and "retry-after" in r.headers
    inst.accepting = True


def test_speech_transcription_images(loaded, admin):
    s = apply(loaded, admin, [TTS1, STT, {"plugin": "fake-chat", "topology": "1card", "cards": [0]}])
    assert s["state"] == "done"
    r = loaded.post("/v1/audio/speech", json={"model": "faketts", "input": "Hello there"}, headers=admin)
    assert r.status_code == 200 and r.content[:4] == b"RIFF"
    wav = r.content
    r = loaded.post("/v1/audio/transcriptions", files={"file": ("a.wav", wav, "audio/wav")},
                    data={"model": "fakestt", "response_format": "json"}, headers=admin)
    assert r.status_code == 200 and "Fake transcription" in r.json()["text"]
    r = loaded.post("/v1/audio/transcriptions", files={"file": ("a.wav", wav, "audio/wav")},
                    data={"model": "fakestt", "response_format": "srt"}, headers=admin)
    assert r.text.startswith("1\n")
    s = apply(loaded, admin, [IMG1])
    r = loaded.post("/v1/images/generations", json={"model": "fakeimage", "prompt": "a moat", "size": "1024x1024"},
                    headers=admin)
    assert r.status_code == 200, r.text
    url = r.json()["data"][0]["url"]
    path = url.split("//", 1)[1].split("/", 1)[1]
    img = loaded.get("/" + path, headers=admin)
    assert img.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert loaded.get("/" + path).status_code == 401
    r = loaded.post("/v1/images/generations", json={"model": "fakeimage", "prompt": "x", "size": "7x7",
                                                    "response_format": "b64_json"}, headers=admin)
    assert r.status_code == 400 and "not warmed up" in r.json()["error"]["message"]


def test_anthropic_messages_nonstream(loaded, admin):
    r = loaded.post("/v1/messages", headers={**admin, **AV}, json={
        "model": "fakechat", "max_tokens": 100, "temperature": 1.0, "system": "be brief",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["type"] == "message" and d["model"] == "fakechat" and d["stop_reason"] == "end_turn"
    assert d["content"][0]["type"] == "text" and d["id"].startswith("msg_")
    assert "forced to 0" in r.headers["moatgate-warning"]  # Anthropic default policy: clamp + warn
    assert d["usage"]["input_tokens"] > 0


def test_anthropic_header_rules(loaded, admin):
    body = {"model": "fakechat", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}
    assert loaded.post("/v1/messages", json=body, headers=admin).status_code == 400
    r = loaded.post("/v1/messages", json=body, headers={**admin, "anthropic-version": "1999-01-01",
                                                        "anthropic-beta": "some-beta"})
    assert r.status_code == 200 and "unknown anthropic-version" in r.headers["moatgate-warning"]
    assert "some-beta" in r.headers["moatgate-warning"]


def test_anthropic_tools_stop_thinking(loaded, admin):
    h = {**admin, **AV}
    tools = [{"name": "get_weather", "description": "w", "input_schema": {
        "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}]
    r = loaded.post("/v1/messages", headers=h, json={"model": "fakechat", "max_tokens": 200, "tools": tools,
                                                     "messages": [{"role": "user", "content": "get_weather now"}]})
    d = r.json()
    assert d["stop_reason"] == "tool_use"
    tu = [b for b in d["content"] if b["type"] == "tool_use"][0]
    assert tu["name"] == "get_weather" and tu["input"] == {"city": "fake"} and tu["id"].startswith("toolu_")
    # tool result round trip
    r = loaded.post("/v1/messages", headers=h, json={"model": "fakechat", "max_tokens": 200, "tools": tools,
                                                     "messages": [
                                                         {"role": "user", "content": "get_weather now"},
                                                         {"role": "assistant", "content": d["content"]},
                                                         {"role": "user", "content": [{"type": "tool_result",
                                                                                       "tool_use_id": tu["id"],
                                                                                       "content": "sunny"}]}]})
    assert r.status_code == 200
    # stop sequence
    r = loaded.post("/v1/messages", headers=h, json={"model": "fakechat", "max_tokens": 200,
                                                     "stop_sequences": ["Moatgate"],
                                                     "messages": [{"role": "user", "content": "hi"}]})
    d = r.json()
    assert d["stop_reason"] == "stop_sequence" and d["stop_sequence"] == "Moatgate"
    assert "Moatgate" not in d["content"][0]["text"]
    # thinking
    r = loaded.post("/v1/messages", headers=h, json={"model": "fakechat", "max_tokens": 200,
                                                     "thinking": {"type": "enabled", "budget_tokens": 1024},
                                                     "messages": [{"role": "user", "content": "hi"}]})
    d = r.json()
    assert d["content"][0]["type"] == "thinking" and d["content"][1]["type"] == "text"
    # rejected: server tools, documents, structured output
    for bad in ({"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
                {"messages": [{"role": "user", "content": [{"type": "document", "source": {}}]}]},
                {"output_config": {"format": {"type": "json_schema"}}},
                {"messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}]}):
        body = {"model": "fakechat", "max_tokens": 10, "messages": [{"role": "user", "content": "x"}], **bad}
        r = loaded.post("/v1/messages", headers=h, json=body)
        assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error", (bad, r.text)


def test_anthropic_stream_event_order(loaded, admin):
    with loaded.stream("POST", "/anthropic/v1/messages", headers={**admin, **AV}, json={
            "model": "fakechat", "max_tokens": 50, "stream": True, "thinking": {"type": "enabled",
                                                                                "budget_tokens": 100},
            "messages": [{"role": "user", "content": "hi"}]}) as r:
        events = [x[7:] for x in r.iter_lines() if x.startswith("event: ")]
    seq = [e for e in events if e != "ping"]
    assert seq[0] == "message_start" and seq[-2:] == ["message_delta", "message_stop"]
    assert seq.count("content_block_start") == seq.count("content_block_stop") == 2


def test_count_tokens(loaded, admin):
    r = loaded.post("/v1/messages/count_tokens", headers={**admin, **AV}, json={
        "model": "fakechat", "messages": [{"role": "user", "content": "one two three"}]})
    assert r.status_code == 200 and r.json()["input_tokens"] > 0


def test_models_listing_shapes_and_dispatch(loaded, admin):
    o = loaded.get("/v1/models", headers=admin).json()
    assert o["object"] == "list" and {m["id"] for m in o["data"]} == {"fakechat", "fakeimage", "fakestt"}
    assert o["data"][0]["object"] == "model" and "moatgate" in o["data"][0]
    a = loaded.get("/v1/models", headers={**admin, **AV}).json()
    assert [m["id"] for m in a["data"]] == ["fakechat"]  # chat only
    assert a["data"][0]["type"] == "model" and a["data"][0]["max_input_tokens"] == 40960
    assert a["first_id"] == a["last_id"] == "fakechat" and a["has_more"] is False
    # prefixed routes ignore the header
    assert "object" in loaded.get("/openai/v1/models", headers={**admin, **AV}).json()
    assert "has_more" in loaded.get("/anthropic/v1/models", headers=admin).json()
    assert loaded.get("/v1/models/fakechat", headers=admin).json()["id"] == "fakechat"
    r = loaded.get("/v1/models/nope", headers=admin)
    assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"
    r = loaded.get("/anthropic/v1/models/nope", headers=admin)
    assert r.json()["error"]["type"] == "not_found_error"
    assert loaded.get("/anthropic/v1/models/fakeimage", headers=admin).status_code == 404


def test_anthropic_pagination(loaded, admin):
    gw = loaded.app.state.core.gateway
    import moatgate.gateway.anthropic_api as aa
    fake = [{"type": "model", "id": f"m{i}", "display_name": f"m{i}", "created_at": f"2026-11-1{i}T00:00:00Z"}
            for i in range(4)]
    orig = aa._sorted_models
    aa._sorted_models = lambda g, p: sorted(fake, key=lambda o: o["created_at"], reverse=True)
    try:
        h = {**admin, **AV}
        p1 = loaded.get("/v1/models?limit=1", headers=h).json()
        assert p1["first_id"] == "m3" and p1["has_more"]
        p2 = loaded.get(f"/v1/models?limit=1&after_id={p1['last_id']}", headers=h).json()
        assert p2["data"][0]["id"] == "m2" and p2["has_more"]
        last = loaded.get("/v1/models?limit=2&after_id=m2", headers=h).json()
        assert [m["id"] for m in last["data"]] == ["m1", "m0"] and not last["has_more"]
        back = loaded.get("/v1/models?limit=1&before_id=m1", headers=h).json()
        assert back["data"][0]["id"] == "m2" and back["has_more"]
        first = loaded.get("/v1/models?limit=5&before_id=m2", headers=h).json()
        assert [m["id"] for m in first["data"]] == ["m3"] and not first["has_more"]
        assert loaded.get("/v1/models?after_id=m1&before_id=m2", headers=h).status_code == 400
        assert loaded.get("/v1/models?after_id=zzz", headers=h).status_code == 400
    finally:
        aa._sorted_models = orig


def test_key_filtering_and_claude_aliases(loaded, admin):
    k = loaded.post("/api/keys", json={"name": "img only", "scopes": {"models": ["fakeimage"]}},
                    headers=admin).json()["key"]
    h = {"Authorization": f"Bearer {k}"}
    assert [m["id"] for m in loaded.get("/v1/models", headers=h).json()["data"]] == ["fakeimage"]
    r = loaded.post("/v1/chat/completions", json={"model": "fakechat", "messages": [{"role": "user",
                                                                                     "content": "x"}]}, headers=h)
    assert r.status_code == 403
    body = {"model": "claude-sonnet-4-5", "max_tokens": 20, "messages": [{"role": "user", "content": "x"}]}
    # aliases off by default
    r = loaded.post("/v1/messages", json=body, headers={**admin, **AV})
    assert r.status_code == 404 and "local models" in r.json()["error"]["message"]
    k2 = loaded.post("/api/keys", json={"name": "agent", "claude_aliases": {"enabled": True,
                                                                            "map": {"claude-*": "fakechat"}}},
                     headers=admin).json()["key"]
    h2 = {"x-api-key": k2, **AV}
    r = loaded.post("/v1/messages", json=body, headers=h2)
    assert r.status_code == 200 and r.json()["model"] == "fakechat"  # never pretends to be Claude
    assert loaded.get("/v1/models/claude-sonnet-4-5", headers=h2).json()["id"] == "fakechat"
    ids = [m["id"] for m in loaded.get("/v1/models", headers=h2).json()["data"]]
    assert "claude-sonnet-4-5" not in ids


def test_load_on_demand(client, admin):
    download_all(client, admin)
    client.post("/api/plans", json={"name": "Voice", "assignments": [TTS1]}, headers=admin)
    r = client.post("/v1/audio/speech", json={"model": "faketts", "input": "hi"}, headers=admin)
    assert r.status_code == 503
    assert "faketts" not in [m["id"] for m in client.get("/v1/models", headers=admin).json()["data"]]
    client.put("/api/models/faketts/settings", json={"load_on_demand": True}, headers=admin)
    assert "faketts" in [m["id"] for m in client.get("/v1/models", headers=admin).json()["data"]]
    r = client.post("/v1/audio/speech", json={"model": "faketts", "input": "hi"}, headers=admin)
    assert r.status_code == 200 and r.content[:4] == b"RIFF"


def test_topology_serves_its_own_model_names(loaded, admin):
    ids = {m["id"] for m in loaded.get("/v1/models", headers=admin).json()["data"]}
    assert "fakestt" in ids and "fakestt-small" not in ids  # only the `cpu` topology is loaded
    r = loaded.post("/v1/audio/transcriptions", files={"file": ("a.wav", b"RIFF", "audio/wav")},
                    data={"model": "fakestt-small"}, headers=admin)
    assert r.status_code == 503
    inst = loaded.app.state.core.controller.instances_for_model("fakestt")[0]
    assert inst.model_names == ["fakestt"]


def test_anthropic_effort_alone_does_not_enable_thinking():
    """Claude Code sends output_config.effort even with thinking off; only `thinking` turns reasoning on."""
    from types import SimpleNamespace

    from moatgate.gateway.anthropic_api import to_openai

    t = SimpleNamespace(name="m", plugin=SimpleNamespace(manifest=SimpleNamespace(vision=False, tool_parser="qwen3")))
    base = {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": "x"}]}
    for extra, want in (({"output_config": {"effort": "high"}}, False),
                        ({"output_config": {"effort": "medium"}}, False),
                        ({"thinking": {"type": "disabled"}, "output_config": {"effort": "high"}}, False),
                        ({"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}, True),
                        ({"thinking": {"type": "enabled", "budget_tokens": 1024}}, True),
                        ({"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}, False)):
        req, ctx = to_openai({**base, **extra}, t, [])
        assert ctx["thinking"] is want, extra
        assert req["chat_template_kwargs"] == {"enable_thinking": want}, extra
    req, ctx = to_openai(base, t, [])
    assert ctx["thinking"] is False and "chat_template_kwargs" not in req



def test_anthropic_stream_runner_native_tool_calls():
    """A runner that parses tool calls itself (tool_parser: none) streams OpenAI delta.tool_calls: they must
    become Anthropic tool_use blocks (stop_reason tool_use), after the thinking/text blocks."""
    import asyncio
    from types import SimpleNamespace

    from moatgate.gateway.anthropic_api import stream_messages

    def chunk(delta, fin=None):
        return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": fin}]})

    lines = [chunk({"role": "assistant", "content": ""}), chunk({"reasoning_content": "Read it."}),
             chunk({"content": "Opening."}),
             chunk({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                    "function": {"name": "Read", "arguments": ""}}]}),
             chunk({"tool_calls": [{"index": 0, "function": {"arguments": "{\"file_path\": "}}]}),
             chunk({"tool_calls": [{"index": 0, "function": {"arguments": "\"README.md\"}"}}]}),
             chunk({"tool_calls": [{"index": 1, "id": "call_b", "type": "function",
                                    "function": {"name": "Bash", "arguments": "{\"command\": \"ls\"}"}}]}),
             chunk({}, "tool_calls"), "data: [DONE]"]

    class _Resp:
        status_code = 200

        async def aiter_lines(self):
            for x in lines:
                yield x

        async def aclose(self):
            pass

    class _Http:
        def build_request(self, *a, **k):
            return None

        async def send(self, req, stream=False):
            return _Resp()

    g = SimpleNamespace(http=_Http(), release=lambda inst, est_tokens=0: None)
    t = SimpleNamespace(name="m", instance=SimpleNamespace(base_url="http://runner"))
    ctx = {"stops": [], "parse_tools": False, "thinking": True}

    async def run():
        return [e async for e in stream_messages(g, t, {}, ctx)]

    events = [json.loads(e.split("data: ", 1)[1]) for e in asyncio.run(run())]
    starts = [e["content_block"] for e in events if e["type"] == "content_block_start"]
    assert [b["type"] for b in starts] == ["thinking", "text", "tool_use", "tool_use"]
    assert [b["name"] for b in starts[2:]] == ["Read", "Bash"]
    stops = [e for e in events if e["type"] == "content_block_stop"]
    assert len(stops) == len(starts)
    args: dict[int, str] = {}
    for e in events:
        if e["type"] == "content_block_delta" and e["delta"]["type"] == "input_json_delta":
            args[e["index"]] = args.get(e["index"], "") + e["delta"]["partial_json"]
    assert [json.loads(v) for _, v in sorted(args.items())] == [{"file_path": "README.md"}, {"command": "ls"}]
    md = [e for e in events if e["type"] == "message_delta"][0]
    assert md["delta"]["stop_reason"] == "tool_use"
