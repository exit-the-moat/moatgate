"""The official `openai` and `anthropic` Python SDKs against a real fake-mode Drawbridge (uvicorn over HTTP)."""

import threading
import time

import anthropic
import httpx
import openai
import pytest
import uvicorn

from conftest import ADMIN_PW, make_settings
from helpers import CHAT1, STT


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    from drawbridge.app import create_app
    from drawbridge.control.supervisor import free_port

    s = make_settings(tmp_path_factory.mktemp("sdk"))
    port = free_port()
    app = create_app(s)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    with httpx.Client(base_url=base, timeout=30) as c:
        c.post("/api/auth/login", json={"password": ADMIN_PW})
        key = c.post("/api/keys", json={"name": "sdk", "scopes": {"admin": True}},
                     headers={"x-drawbridge-csrf": "1"}).json()["key"]
        h = {"Authorization": f"Bearer {key}"}
        for w in c.get("/api/models", headers=h).json()["weights"]:
            c.post("/api/downloads", json={"repo": w["repo"], "revision": w["revision"], "accept_licence": True},
                   headers=h)
        for _ in range(200):
            if all(w["state"] == "downloaded" for w in c.get("/api/models", headers=h).json()["weights"]):
                break
            time.sleep(0.05)
        sid = c.post("/api/apply", json={"assignments": [CHAT1, STT]}, headers=h).json()["id"]
        for _ in range(600):
            st = c.get(f"/api/switches/{sid}", headers=h).json()
            if st["state"] != "running":
                break
            time.sleep(0.1)
        assert st["state"] == "done", st["log"]
    yield base, key
    srv.should_exit = True
    th.join(timeout=30)


def test_openai_sdk(server):
    base, key = server
    client = openai.OpenAI(base_url=base + "/v1", api_key=key)
    ids = {m.id for m in client.models.list()}
    assert ids == {"fakechat", "fakestt"}
    assert client.models.retrieve("fakechat").id == "fakechat"
    r = client.chat.completions.create(model="fakechat", messages=[{"role": "user", "content": "hello"}],
                                       temperature=0)
    assert "fake reply" in r.choices[0].message.content
    parts = []
    for chunk in client.chat.completions.create(model="fakechat", stream=True,
                                                messages=[{"role": "user", "content": "stream please"}],
                                                stream_options={"include_usage": True}):
        if chunk.choices and chunk.choices[0].delta.content:
            parts.append(chunk.choices[0].delta.content)
    assert "fake reply" in "".join(parts)
    with pytest.raises(openai.NotFoundError):
        client.models.retrieve("nope")
    with pytest.raises(openai.BadRequestError):
        client.chat.completions.create(model="fakechat", temperature=0.9,
                                       messages=[{"role": "user", "content": "x"}])
    # the /openai prefix works the same
    c2 = openai.OpenAI(base_url=base + "/openai/v1", api_key=key)
    assert {m.id for m in c2.models.list()} == ids
    t = client.audio.transcriptions.create(model="fakestt", file=("a.wav", b"RIFF0000WAVE", "audio/wav"))
    assert "Fake transcription" in t.text


def test_anthropic_sdk(server):
    base, key = server
    for b in (base, base + "/anthropic"):
        client = anthropic.Anthropic(base_url=b, api_key=key, max_retries=0)
        models = client.models.list()
        assert [m.id for m in models.data] == ["fakechat"]
        assert client.models.retrieve("fakechat").id == "fakechat"
        msg = client.messages.create(model="fakechat", max_tokens=64,
                                     messages=[{"role": "user", "content": "hello"}])
        assert msg.model == "fakechat" and msg.content[0].type == "text"
        assert msg.stop_reason == "end_turn"
        with client.messages.stream(model="fakechat", max_tokens=64,
                                    messages=[{"role": "user", "content": "stream"}]) as stream:
            text = "".join(stream.text_stream)
            final = stream.get_final_message()
        assert "fake reply" in text and final.stop_reason == "end_turn"
        n = client.messages.count_tokens(model="fakechat", messages=[{"role": "user", "content": "a b c"}])
        assert n.input_tokens > 0
        tools = [{"name": "get_weather", "description": "weather", "input_schema": {
            "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}]
        msg = client.messages.create(model="fakechat", max_tokens=64, tools=tools,
                                     messages=[{"role": "user", "content": "call get_weather"}])
        assert msg.stop_reason == "tool_use"
        assert [b.name for b in msg.content if b.type == "tool_use"] == ["get_weather"]
        with client.messages.stream(model="fakechat", max_tokens=64, tools=tools,
                                    messages=[{"role": "user", "content": "call get_weather"}]) as stream:
            final = stream.get_final_message()
        tu = [b for b in final.content if b.type == "tool_use"][0]
        assert tu.input == {"city": "fake"}
        with pytest.raises(anthropic.NotFoundError):
            client.messages.create(model="claude-nope", max_tokens=5, messages=[{"role": "user", "content": "x"}])
        with pytest.raises(anthropic.AuthenticationError):
            anthropic.Anthropic(base_url=b, api_key="sk-dbr-00000000-bad", max_retries=0).models.list()
