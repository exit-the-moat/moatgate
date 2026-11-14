"""Generic fake runners for ``DRAWBRIDGE_FAKE=1`` (plan section 7, "GPU-less dev mode").

``python -m drawbridge_runner.fakes --modality chat|tts|stt|image``

- chat: deterministic word-by-word replies, OpenAI chat shape (stream + non-stream), ``reasoning_content`` when
  thinking is on, Qwen-style ``<tool_call>`` output when a tool's name appears in the last user message, ``/tokenize``.
- tts: a short sine tone as WAV (or raw PCM), length grows with the text.
- stt: a fake transcript naming the upload size (plugins may use faster-whisper for real instead).
- image: a placeholder PNG (brand colours) with prompt and seed in a PNG text chunk.

Fake load phases: ``cache_build`` (first load per cache dir only), ``loading``, ``warmup``. Failure injection for tests:
``DRAWBRIDGE_FAKE_FAIL_OPEN=N`` fails the first N device opens with the known ethernet-core signature;
``DRAWBRIDGE_FAKE_UNCLEAN_STOP=1`` exits without the close marker.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import math
import os
import re
import struct
import sys
import time
import uuid
import wave
import zlib
from pathlib import Path

from . import Runner, env_cards, fake_sleep

WORD_RE = re.compile(r"\S+\s*")


def speed() -> float:
    return float(os.environ.get("DRAWBRIDGE_FAKE_SPEED", "1.0"))


def fake_load(r: Runner, open_s: float = 1.0, load_s: float = 2.0, warm_s: float = 1.5, cache_s: float = 3.0) -> None:
    cache = Path(os.environ.get("DRAWBRIDGE_CACHE_DIR", ".")) if os.environ.get("DRAWBRIDGE_CACHE_DIR") else None
    r.phase("opening", 0.02, f"opening cards {env_cards() or 'none (CPU)'}")
    fake_sleep(open_s)
    fails = int(os.environ.get("DRAWBRIDGE_FAKE_FAIL_OPEN", "0"))
    if fails and cache is not None:
        cache.mkdir(parents=True, exist_ok=True)
        counter = cache / ".fake_fail_count"
        n = int(counter.read_text()) if counter.exists() else 0
        if n < fails:
            counter.write_text(str(n + 1))
            r.log("Timed out while waiting for active ethernet core (fake failure injected)")
            os._exit(3)  # a failed open never reaches a clean close
    if cache is not None and not (cache / ".fake_cache_built").exists():
        steps = 5
        for i in range(steps):
            r.phase("cache_build", 0.05 + 0.35 * i / steps, f"building tensor cache (first run only) {i + 1}/{steps}")
            fake_sleep(cache_s / steps)
        cache.mkdir(parents=True, exist_ok=True)
        (cache / ".fake_cache_built").write_text(time.strftime("%Y-%m-%dT%H:%M:%S"))
    steps = 4
    for i in range(steps):
        r.phase("loading", 0.4 + 0.4 * i / steps, f"weights {i + 1}/{steps}")
        fake_sleep(load_s / steps)
    r.phase("warmup", 0.85, "warm-up request")
    fake_sleep(warm_s)


# ------------------------------------------------------------------------------------------------ chat
def _last_user_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                return " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _count_tokens(messages: list[dict] | None = None, prompt: str | None = None, tools: list | None = None) -> int:
    text = prompt or ""
    for m in messages or []:
        c = m.get("content")
        text += " " + (c if isinstance(c, str) else json.dumps(c))
    if tools:
        text += " " + json.dumps(tools)
    return max(1, len(re.findall(r"\w+|[^\w\s]", text)))


def _fake_tool_call(tools: list[dict], user: str) -> str | None:
    for t in tools or []:
        fn = t.get("function", t)
        name = fn.get("name")
        if name and name in user:
            schema = fn.get("parameters") or fn.get("input_schema") or {}
            args = {k: "fake" for k in schema.get("required", [])}
            return "<tool_call>\n" + json.dumps({"name": name, "arguments": args}) + "\n</tool_call>"
    return None


def build_chat(r: Runner, model_names: list[str]) -> None:
    from fastapi import Request
    from fastapi.responses import JSONResponse, StreamingResponse

    def reply_for(body: dict) -> tuple[str, str | None]:
        msgs = body.get("messages", [])
        user = _last_user_text(msgs)
        tc = _fake_tool_call(body.get("tools") or [], user)
        if tc:
            return "Let me call a tool.\n" + tc, None
        thinking = None
        if (body.get("chat_template_kwargs") or {}).get("enable_thinking"):
            thinking = "The user wrote something; a fake model answers it politely."
        short = " ".join(user.split()[:24])
        return (f"This is a fake reply from {body.get('model')} in Drawbridge fake mode. "
                f"No card was used. You said: {short}"), thinking

    @r.app.post("/tokenize")
    async def tokenize(body: dict):
        n = _count_tokens(body.get("messages"), body.get("prompt"), body.get("tools"))
        return {"count": n, "tokens": n}

    @r.app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        if not r.ready.is_set():
            return JSONResponse({"error": {"message": "not ready", "type": "server_error"}}, status_code=503)
        text, thinking = reply_for(body)
        max_tokens = body.get("max_tokens") or body.get("max_completion_tokens") or 4096
        words = WORD_RE.findall(text)
        finish = "stop"
        if len(words) > max_tokens:
            words, finish = words[:max_tokens], "length"
        prompt_tokens = _count_tokens(body.get("messages"), tools=body.get("tools"))
        cid = "chatcmpl-" + uuid.uuid4().hex[:20]
        created = int(time.time())
        model = body.get("model", model_names[0])
        r.metrics["requests"] = r.metrics.get("requests", 0) + 1
        if not body.get("stream"):
            msg = {"role": "assistant", "content": "".join(words)}
            if thinking:
                msg["reasoning_content"] = thinking
            return {"id": cid, "object": "chat.completion", "created": created, "model": model,
                    "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                    "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": len(words),
                              "total_tokens": prompt_tokens + len(words)}}

        include_usage = (body.get("stream_options") or {}).get("include_usage")
        delay = 0.03 * speed()

        async def gen():
            def chunk(delta: dict, fin=None):
                return "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created,
                                              "model": model, "choices": [{"index": 0, "delta": delta,
                                                                           "finish_reason": fin}]}) + "\n\n"
            yield chunk({"role": "assistant", "content": ""})
            if thinking:
                for w in WORD_RE.findall(thinking):
                    yield chunk({"reasoning_content": w})
                    await asyncio.sleep(delay)
            for w in words:
                yield chunk({"content": w})
                await asyncio.sleep(delay)
            yield chunk({}, finish)
            if include_usage:
                yield "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created,
                                             "model": model, "choices": [],
                                             "usage": {"prompt_tokens": prompt_tokens,
                                                       "completion_tokens": len(words),
                                                       "total_tokens": prompt_tokens + len(words)}}) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")


# ------------------------------------------------------------------------------------------------ tts
def sine_wav(seconds: float, rate: int = 24000, freq: float = 440.0) -> bytes:
    n = int(seconds * rate)
    frames = b"".join(struct.pack("<h", int(6000 * math.sin(2 * math.pi * freq * i / rate)
                                            * min(1.0, i / 800, (n - i) / 800))) for i in range(n))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return buf.getvalue()


def build_tts(r: Runner) -> None:
    from fastapi import Request
    from fastapi.responses import JSONResponse, Response

    @r.app.post("/v1/audio/speech")
    async def speech(request: Request):
        body = await request.json()
        text = body.get("input", "")
        fmt = body.get("response_format", "wav")
        if fmt not in ("wav", "pcm"):
            return JSONResponse({"error": {"message": f"response_format '{fmt}' is not available in fake mode "
                                                      "(wav, pcm)", "type": "invalid_request_error"}},
                                status_code=400)
        secs = min(8.0, 0.4 + 0.05 * len(text))
        wav = sine_wav(secs)
        if fmt == "pcm":
            return Response(wav[44:], media_type="audio/pcm")
        return Response(wav, media_type="audio/wav")


# ------------------------------------------------------------------------------------------------ stt
def build_stt(r: Runner) -> None:
    from fastapi import File, Form, UploadFile
    from fastapi.responses import PlainTextResponse

    @r.app.post("/v1/audio/transcriptions")
    async def transcribe(file: UploadFile = File(...), model: str = Form(""), response_format: str = Form("json"),
                         language: str | None = Form(None)):
        data = await file.read()
        text = f"Fake transcription of {len(data)} bytes of audio from {file.filename or 'upload'}."
        if response_format == "text":
            return PlainTextResponse(text)
        if response_format == "srt":
            return PlainTextResponse(f"1\n00:00:00,000 --> 00:00:02,000\n{text}\n")
        if response_format == "vtt":
            return PlainTextResponse(f"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n{text}\n")
        if response_format == "verbose_json":
            return {"task": "transcribe", "language": language or "en", "duration": 2.0, "text": text,
                    "segments": [{"id": 0, "start": 0.0, "end": 2.0, "text": text}]}
        return {"text": text}


# ------------------------------------------------------------------------------------------------ image
def placeholder_png(w: int, h: int, prompt: str, seed: int) -> bytes:
    """A gradient from navy to teal; prompt and seed in tEXt chunks (no Pillow needed)."""
    w, h = max(8, min(w, 2048)), max(8, min(h, 2048))
    rows = []
    for y in range(h):
        t = y / max(1, h - 1)
        r_, g_, b_ = int(1 + 17 * t), int(34 + 179 * t * 0.7), int(67 + 142 * t * 0.7)
        rows.append(b"\x00" + bytes((r_, g_, b_)) * w)
    raw = zlib.compress(b"".join(rows), 6)

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"prompt\x00" + prompt.encode("latin-1", "replace")[:1000])
            + chunk(b"tEXt", b"seed\x00" + str(seed).encode())
            + chunk(b"tEXt", b"Software\x00Drawbridge fake mode")
            + chunk(b"IDAT", raw) + chunk(b"IEND", b""))


def build_image(r: Runner, sizes: list[str]) -> None:
    from fastapi import Request
    from fastapi.responses import JSONResponse

    @r.app.post("/v1/images/generations")
    async def gen(request: Request):
        body = await request.json()
        size = body.get("size") or sizes[0]
        if size not in sizes:
            return JSONResponse({"error": {"message": f"size '{size}' is not warmed up; available: "
                                                      f"{', '.join(sizes)}", "type": "invalid_request_error",
                                           "param": "size"}}, status_code=400)
        w, h = (int(x) for x in size.split("x"))
        n = int(body.get("n") or 1)
        extra = body.get("extra") or {}
        seed = int(extra.get("seed", body.get("seed", 0)) or 0)
        await asyncio.sleep(0.5 * speed())
        # The placeholder is small: generated at 1/8 of the requested size to keep fake mode fast.
        data = [{"b64_json": base64.b64encode(placeholder_png(w // 8, h // 8, body.get("prompt", ""),
                                                              seed + i)).decode(),
                 "revised_prompt": body.get("prompt", "")} for i in range(n)]
        return {"created": int(time.time()), "data": data}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modality", required=True, choices=["chat", "tts", "stt", "image"])
    ap.add_argument("--name", default=os.environ.get("DRAWBRIDGE_PLUGIN_ID", "fake"))
    ap.add_argument("--sizes", default="1024x1024,1920x1088")
    a = ap.parse_args(argv)
    names = [n for n in os.environ.get("DRAWBRIDGE_MODEL_NAMES", a.name).split(",") if n]
    r = Runner(a.name, close_marker=os.environ.get("DRAWBRIDGE_CLOSE_MARKER_TEXT", "DRAWBRIDGE_CLOSED"))
    if a.modality == "chat":
        build_chat(r, names)
    elif a.modality == "tts":
        build_tts(r)
    elif a.modality == "stt":
        build_stt(r)
    else:
        build_image(r, a.sizes.split(","))
    cpu = a.modality == "stt"
    r.on_close(lambda: r.log("closing device" if not cpu else "closing"))
    r.run(lambda rr: fake_load(rr, open_s=0.3 if cpu else 1.0, cache_s=0 if cpu else 3.0))


if __name__ == "__main__":
    main(sys.argv[1:])
