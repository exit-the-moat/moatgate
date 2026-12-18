"""Generic fake runners for ``MOATGATE_FAKE=1`` (plan section 7, "GPU-less dev mode").

``python -m moatgate_runner.fakes --modality chat|tts|stt|image|video|music``

- chat: deterministic word-by-word replies, OpenAI chat shape (stream + non-stream), ``reasoning_content`` when
  thinking is on, Qwen-style ``<tool_call>`` output when a tool's name appears in the last user message, ``/tokenize``.
- tts: a short sine tone as WAV (or raw PCM), length grows with the text.
- stt: a fake transcript naming the upload size (plugins may use faster-whisper for real instead).
- image: a placeholder PNG (brand colours) with prompt and seed in a PNG text chunk, plus ``/v1/images/edits``.
- video: a placeholder clip (MP4 if ffmpeg is present, else a valid minimal MP4 box + brand-coloured PNG poster).
- music: a multi-note stereo/mono WAV arpeggio scaled to the requested duration.

Fake load phases: ``cache_build`` (first load per cache dir only), ``loading``, ``warmup``. Failure injection for tests:
``MOATGATE_FAKE_FAIL_OPEN=N`` fails the first N device opens with the known ethernet-core signature;
``MOATGATE_FAKE_UNCLEAN_STOP=1`` exits without the close marker.
"""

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

from fastapi import File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse

from . import Runner, env_cards, fake_sleep

WORD_RE = re.compile(r"\S+\s*")


def speed() -> float:
    return float(os.environ.get("MOATGATE_FAKE_SPEED", "1.0"))


def fake_load(r: Runner, open_s: float = 1.0, load_s: float = 2.0, warm_s: float = 1.5, cache_s: float = 3.0) -> None:
    cache = Path(os.environ.get("MOATGATE_CACHE_DIR", ".")) if os.environ.get("MOATGATE_CACHE_DIR") else None
    r.phase("opening", 0.02, f"opening cards {env_cards() or 'none (CPU)'}")
    fake_sleep(open_s)
    fail_load = os.environ.get("MOATGATE_FAKE_FAIL_LOAD", "").strip()
    if fail_load:
        r.fail(f"fake load error: {fail_load}")
        os._exit(2)
    fails = int(os.environ.get("MOATGATE_FAKE_FAIL_OPEN", "0"))
    fail_fabric = int(os.environ.get("MOATGATE_FAKE_FAIL_FABRIC", "0"))
    if (fails or fail_fabric) and cache is not None:
        cache.mkdir(parents=True, exist_ok=True)
        counter = cache / ".fake_fail_count"
        n = int(counter.read_text()) if counter.exists() else 0
        if n < (fails or fail_fabric):
            counter.write_text(str(n + 1))
            if fail_fabric:
                r.log("tt::tt_metal::FabricFirmwareInitializer::wait_for_fabric_router_sync(unsigned int) const")
            else:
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
        return (f"This is a fake reply from {body.get('model')} in Moatgate fake mode. "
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
        stops = body.get("stop")
        if isinstance(stops, str):
            stops = [stops]
        if isinstance(stops, list):
            for st in stops:
                if st and st in text:
                    text = text.split(st, 1)[0]
                    break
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
                    if await request.is_disconnected():
                        return
                    yield chunk({"reasoning_content": w})
                    await asyncio.sleep(delay)
            for w in words:
                if await request.is_disconnected():
                    return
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
            + chunk(b"tEXt", b"Software\x00Moatgate fake mode")
            + chunk(b"IDAT", raw) + chunk(b"IEND", b""))


def build_image(r: Runner, sizes: list[str]) -> None:
    def _validate_size(body: dict) -> tuple[str, int, int] | JSONResponse:
        size = body.get("size") or sizes[0]
        if size not in sizes:
            return JSONResponse({"error": {"message": f"size '{size}' is not warmed up; available: "
                                                      f"{', '.join(sizes)}", "type": "invalid_request_error",
                                           "param": "size"}}, status_code=400)
        w, h = (int(x) for x in size.split("x"))
        return size, w, h

    @r.app.post("/v1/images/generations")
    async def gen(request: Request):
        body = await request.json()
        res = _validate_size(body)
        if isinstance(res, JSONResponse):
            return res
        _size, w, h = res
        n = int(body.get("n") or 1)
        extra = body.get("extra") or {}
        seed = int(extra.get("seed", body.get("seed", 0)) or 0)
        await asyncio.sleep(0.5 * speed())
        # The placeholder is small: generated at 1/8 of the requested size to keep fake mode fast.
        data = [{"b64_json": base64.b64encode(placeholder_png(w // 8, h // 8, body.get("prompt", ""),
                                                              seed + i)).decode(),
                 "revised_prompt": body.get("prompt", "")} for i in range(n)]
        return {"created": int(time.time()), "data": data}

    @r.app.post("/v1/images/edits")
    async def edit(request: Request):
        body = await request.json()
        res = _validate_size(body)
        if isinstance(res, JSONResponse):
            return res
        _size, w, h = res
        n = int(body.get("n") or 1)
        extra = body.get("extra") or {}
        seed = int(extra.get("seed", body.get("seed", 0)) or 0)
        refs = len(body.get("images") or ([body["image"]] if body.get("image") else []))
        await asyncio.sleep(0.5 * speed())
        prompt = f"[edit refs={refs}] {body.get('prompt', '')}"
        data = [{"b64_json": base64.b64encode(placeholder_png(w // 8, h // 8, prompt, seed + i)).decode(),
                 "revised_prompt": prompt} for i in range(n)]
        return {"created": int(time.time()), "data": data}


# ------------------------------------------------------------------------------------------------ video
def _minimal_mp4_bytes(w: int, h: int, seconds: float, fps: int) -> tuple[bytes, str]:
    """Generate a tiny playable MP4 via ffmpeg if installed, otherwise a minimal valid ftyp+moov+mdat container."""
    import shutil
    import subprocess
    import tempfile

    ff = shutil.which("ffmpeg")
    if ff:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "fake.mp4"
            dur = max(0.5, min(seconds, 2.0))
            p = subprocess.run(
                [ff, "-y", "-f", "lavfi", "-i", f"color=c=#012243:s={max(64, w // 4)}x{max(64, h // 4)}:r={fps}:d={dur}",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)],
                capture_output=True, timeout=15,
            )
            if p.returncode == 0 and out.is_file():
                return out.read_bytes(), "video/mp4"

    def box(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", 8 + len(payload)) + tag + payload

    ftyp = box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
    mdat = box(b"mdat", b"\x00\x00\x00\x00")
    mvhd = box(b"mvhd", struct.pack(">IIIIII", 0, 0, 0, 1000, int(max(1, seconds) * 1000), 0x00010000) + b"\x01\x00" + b"\x00" * 70 + struct.pack(">I", 2))
    moov = box(b"moov", mvhd)
    return ftyp + mdat + moov, "video/mp4"


def build_video(r: Runner, sizes: list[str]) -> None:
    @r.app.post("/v1/videos")
    async def video(request: Request):
        body = await request.json()
        size = body.get("size") or sizes[0]
        if size not in sizes:
            return JSONResponse({"error": {"message": f"size '{size}' is not warmed up; available: "
                                                      f"{', '.join(sizes)}", "type": "invalid_request_error",
                                           "param": "size"}}, status_code=400)
        w, h = (int(x) for x in size.split("x"))
        frames = int(body.get("frames") or 121)
        fps = int(body.get("fps") or 24)
        extra = body.get("extra") or {}
        seed = int(extra.get("seed", body.get("seed", 0)) or 0)
        task = str(body.get("task") or body.get("mode") or "t2v")
        prompt = body.get("prompt") or f"fake {task} clip"
        job_id = str(body.get("_job_id") or request.headers.get("x-moatgate-job-id") or uuid.uuid4().hex[:12])
        r.job_start(job_id, 4, f"encoding {task} clip")
        for step, label in ((1, "preparing latent frames"), (2, "denoising stage 1/2"),
                            (3, "denoising stage 2/2"), (4, "muxing clip")):
            if r.job_cancelled(job_id):
                return JSONResponse({"error": {"message": "cancelled by user", "type": "cancelled"}}, status_code=499)
            r.job_step(job_id, step, 4, label)
            await asyncio.sleep(0.15 * speed())
        dur = round(frames / max(1, fps), 2)
        clip_bytes, mime = await asyncio.to_thread(_minimal_mp4_bytes, w, h, dur, fps)
        poster = placeholder_png(w // 4, h // 4, f"[{task}] {prompt}", seed)
        r.job_done(job_id)
        r.metrics["videos"] = r.metrics.get("videos", 0) + 1
        return {
            "b64_data": base64.b64encode(clip_bytes).decode(),
            "poster_b64": base64.b64encode(poster).decode(),
            "mime_type": mime,
            "ext": "mp4",
            "width": w,
            "height": h,
            "frames": frames,
            "fps": fps,
            "duration_s": dur,
            "seed": seed,
            "task": task,
            "ai_generated": True,
            "fake": True,
        }


# ------------------------------------------------------------------------------------------------ music
def music_wav(seconds: float, rate: int = 32000, seed: int = 0) -> bytes:
    """Synthesize a clean multi-note arpeggio WAV in pure Python (playable in every browser)."""
    secs = max(1.0, min(seconds, 12.0))
    n = int(secs * rate)
    notes = [261.63, 329.63, 392.00, 523.25]  # C4 E4 G4 C5
    step_n = max(1, int(0.35 * rate))
    frames = bytearray()
    for i in range(n):
        idx = ((i // step_n) + abs(seed)) % len(notes)
        freq = notes[idx]
        env = min(1.0, (i % step_n) / 400, (step_n - (i % step_n)) / 400, (n - i) / 800)
        val = int(5000 * env * (0.7 * math.sin(2 * math.pi * freq * i / rate)
                                + 0.3 * math.sin(2 * math.pi * (freq * 0.5) * i / rate)))
        frames.extend(struct.pack("<hh", val, val))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


def build_music(r: Runner) -> None:
    @r.app.post("/v1/audio/music")
    async def music(request: Request):
        body = await request.json()
        extra = body.get("extra") or {}
        seed = int(extra.get("seed", body.get("seed", 0)) or 0)
        req_dur = float(body.get("duration_s") or body.get("length_s") or 6.0)
        job_id = str(body.get("_job_id") or request.headers.get("x-moatgate-job-id") or uuid.uuid4().hex[:12])
        r.job_start(job_id, 4, "composing music")
        for step, label in ((1, "planning harmonic structure"), (2, "synthesizing stems"),
                            (3, "mixing stereo tracks"), (4, "mastering WAV")):
            if r.job_cancelled(job_id):
                return JSONResponse({"error": {"message": "cancelled by user", "type": "cancelled"}}, status_code=499)
            r.job_step(job_id, step, 4, label)
            await asyncio.sleep(0.125 * speed())
        wav = music_wav(min(req_dur, 8.0), rate=32000, seed=seed)
        r.job_done(job_id)
        r.metrics["songs"] = r.metrics.get("songs", 0) + 1
        return {
            "b64_data": base64.b64encode(wav).decode(),
            "mime_type": "audio/wav",
            "ext": "wav",
            "duration_s": round(min(req_dur, 8.0), 2),
            "sample_rate": 32000,
            "channels": 2,
            "seed": seed,
            "ai_generated": True,
            "fake": True,
        }


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modality", required=True, choices=["chat", "tts", "stt", "image", "video", "music"])
    ap.add_argument("--name", default=os.environ.get("MOATGATE_PLUGIN_ID", "fake"))
    ap.add_argument("--sizes", default="1024x1024,1920x1088,1376x768,832x480,1280x704,1280x720")
    a = ap.parse_args(argv)
    names = [n for n in os.environ.get("MOATGATE_MODEL_NAMES", a.name).split(",") if n]
    r = Runner(a.name, close_marker=os.environ.get("MOATGATE_CLOSE_MARKER_TEXT", "MOATGATE_CLOSED"))
    if a.modality == "chat":
        build_chat(r, names)
    elif a.modality == "tts":
        build_tts(r)
    elif a.modality == "stt":
        build_stt(r)
    elif a.modality == "image":
        build_image(r, a.sizes.split(","))
    elif a.modality == "video":
        build_video(r, a.sizes.split(","))
    else:
        build_music(r)
    cpu = a.modality == "stt"
    r.on_close(lambda: r.log("closing device" if not cpu else "closing"))
    r.run(lambda rr: fake_load(rr, open_s=0.3 if cpu else 1.0, cache_s=0 if cpu else 3.0))


if __name__ == "__main__":
    main(sys.argv[1:])
