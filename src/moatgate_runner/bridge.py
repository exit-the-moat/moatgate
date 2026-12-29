"""Real-card adapter bridges for Tenstorrent Blackhole plugins.

Two reusable bridge patterns:
- ``HttpBridgeAdapter``: Launches an upstream command (e.g. ``serve.sh``, ``vllm serve``, ``df_server.py``,
  ``tts-server``) on a private loopback port, waits for its health endpoint, proxies HTTP/SSE requests from
  ``moatgate_runner.Runner``, and terminates cleanly with close hooks on shutdown.
- ``CliJobAdapter``: Wraps a persistent or per-request image/video/music inference script or Python command,
  managing warmup, progress reporting (``MOATGATE_PROGRESS <step>/<total> <detail>`` stdout markers),
  cancellation on ``POST /jobs/{id}/cancel``, and returning base64 PNG/MP4/WAV payloads.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import Runner, env_cards


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _tt_env(cards: list[int] | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    c = cards if cards is not None else env_cards()
    if c:
        joined = ",".join(str(x) for x in c)
        env.setdefault("MOATGATE_CARDS", joined)
        env.setdefault("TT_VISIBLE_DEVICES", joined)
        env.setdefault("MESH_DEVICE", f"N{len(c)}" if len(c) > 1 else "N1")
    if extra:
        env.update(extra)
    return env


def _resolve_command(cmd_env_var: str, default_candidates: list[Path | str],
                     backend_host: str = "127.0.0.1", backend_port: int = 0) -> list[str] | None:
    """Resolve an upstream serve/inference command from env var or known local script candidates."""
    raw = os.environ.get(cmd_env_var, "").strip()
    if raw:
        return [tok.replace("{host}", backend_host).replace("{port}", str(backend_port))
                for tok in shlex.split(raw)]
    for cand in default_candidates:
        p = Path(cand)
        if p.is_file():
            if p.suffix == ".sh":
                bash = shutil.which("bash") or "/bin/bash"
                return [bash, str(p)]
            if p.suffix == ".py":
                return [sys.executable, str(p)]
            return [str(p)]
    return None


DEFAULT_BACKEND_STOP_GRACE_S = 8.0


def _backend_stop_grace_s(override: float | None = None) -> float:
    """SIGTERM grace window for HttpBridgeAdapter.stop_backend() before escalating to SIGKILL.

    Strictly shorter than Supervisor.stop()'s grace deadline so the runner always SIGKILLs
    a hung backend process group before the supervisor kills the runner itself.
    """
    if override is not None:
        return max(0.1, float(override))
    raw = os.environ.get("MOATGATE_BACKEND_STOP_GRACE_S", "").strip()
    if raw:
        try:
            return max(0.1, float(raw))
        except ValueError:
            pass
    return DEFAULT_BACKEND_STOP_GRACE_S


class HttpBridgeAdapter:
    """Bridges ``Runner`` HTTP/SSE routes to a managed upstream server subprocess."""

    def __init__(self, runner: Runner, *, cmd_env_var: str, script_candidates: list[Path | str] | None = None,
                 health_paths: tuple[str, ...] = ("/health", "/v1/models"),
                 routes: tuple[str, ...] = ("/v1/chat/completions", "/v1/completions", "/tokenize",
                                            "/v1/audio/speech", "/v1/images/generations"),
                 startup_timeout_s: float = 1800.0,
                 stop_grace_s: float | None = None):
        self.runner = runner
        self.cmd_env_var = cmd_env_var
        self.script_candidates = list(script_candidates or [])
        self.health_paths = health_paths
        self.routes = routes
        self.startup_timeout_s = startup_timeout_s
        self.stop_grace_s = stop_grace_s
        self.backend_port = _free_port()
        self.backend_url = f"http://127.0.0.1:{self.backend_port}"
        self.proc: subprocess.Popen | None = None
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=None, write=120.0, pool=None))
        self._stop_requested = False
        self._stop_lock = threading.Lock()

        self._mount_routes()
        self.runner.on_close(self.stop_backend)
        atexit.register(self.stop_backend)

    def _mount_routes(self) -> None:
        for route in self.routes:
            self._register_proxy(route)

    def _register_proxy(self, route: str) -> None:
        @self.runner.app.post(route)
        async def _proxy(request: Request, _route: str = route):
            if not self.runner.ready.is_set():
                return JSONResponse({"error": {"message": "backend loading", "type": "server_error"}}, status_code=503)
            raw_body = await request.body()
            headers = {k: v for k, v in request.headers.items()
                       if k.lower() not in ("host", "content-length", "connection")}
            stream_mode = False
            if "json" in headers.get("content-type", "").lower() and raw_body:
                try:
                    parsed = json.loads(raw_body)
                    stream_mode = bool(parsed.get("stream"))
                except ValueError:
                    pass
            req = self._client.build_request("POST", self.backend_url + _route, content=raw_body, headers=headers)
            try:
                resp = await self._client.send(req, stream=True)
            except httpx.ConnectError:
                code = self.proc.poll() if self.proc is not None else None
                msg = (f"backend process exited (code {code}); the instance is restarting or failed"
                       if code is not None else "backend not reachable")
                return JSONResponse({"error": {"message": msg, "type": "overloaded_error"}}, status_code=503)
            ct = resp.headers.get("content-type", "application/json")
            if stream_mode or "event-stream" in ct or "audio/" in ct or "octet-stream" in ct:
                async def _gen():
                    try:
                        async for chunk in resp.aiter_raw():
                            if await request.is_disconnected():
                                break
                            yield chunk
                    finally:
                        await resp.aclose()

                return StreamingResponse(_gen(), status_code=resp.status_code, media_type=ct)
            body = await resp.aread()
            await resp.aclose()
            return Response(content=body, status_code=resp.status_code, media_type=ct)

    def load(self, r: Runner) -> None:
        cmd = _resolve_command(self.cmd_env_var, self.script_candidates, "127.0.0.1", self.backend_port)
        if not cmd:
            msg = (f"No backend configured for {r.name}: set {self.cmd_env_var} or place serve script at "
                   f"{', '.join(str(x) for x in self.script_candidates) or 'adapter runtime'}")
            r.fail(msg)
            raise RuntimeError(msg)

        env = _tt_env()
        env.update({
            "HOST": "127.0.0.1",
            "PORT": str(self.backend_port),
            "MOATGATE_BACKEND_PORT": str(self.backend_port),
        })
        r.phase("opening", 0.05, f"launching backend on port {self.backend_port}")
        popen_kw: dict[str, Any] = {}
        if os.name == "posix":
            popen_kw["start_new_session"] = True
        with self._stop_lock:
            if self._stop_requested:
                return
            self.proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **popen_kw)

        last_activity = [time.monotonic()]

        def _pump_logs():
            assert self.proc and self.proc.stdout
            for line in self.proc.stdout:
                txt = line.rstrip()
                if txt:
                    last_activity[0] = time.monotonic()
                    r.log(txt)

        threading.Thread(target=_pump_logs, daemon=True).start()
        threading.Thread(target=self._watch_backend, args=(r,), name="backend-watchdog", daemon=True).start()

        t_start = time.monotonic()
        hard_deadline = t_start + max(self.startup_timeout_s * 4.0, 2400.0)
        r.phase("loading", 0.25, "waiting for upstream server health")
        with httpx.Client(timeout=2.0) as hc:
            while not self._stop_requested:
                now = time.monotonic()
                if now >= hard_deadline or (now - last_activity[0]) >= self.startup_timeout_s:
                    break
                if self.proc.poll() is not None:
                    raise RuntimeError(f"upstream backend exited early with code {self.proc.returncode}")
                for hp in self.health_paths:
                    try:
                        res = hc.get(self.backend_url + hp)
                        if res.status_code < 400:
                            is_ready = True
                            if "json" in res.headers.get("content-type", "").lower():
                                try:
                                    payload = res.json()
                                    if isinstance(payload, dict) and "ready" in payload and not payload["ready"]:
                                        is_ready = False
                                except ValueError:
                                    pass
                            if is_ready:
                                r.phase("warmup", 0.9, "upstream backend healthy")
                                return
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(0.5)
        if self._stop_requested:
            return
        raise RuntimeError(
            f"upstream backend timed out after {int(time.monotonic() - t_start)}s "
            f"(idle {int(time.monotonic() - last_activity[0])}s, limit {self.startup_timeout_s}s)"
        )

    def _watch_backend(self, r: Runner) -> None:
        """If the backend dies on its own (crash), fail the runner and exit so Moatgate stops routing to it."""
        proc = self.proc
        if proc is None:
            return
        rc = proc.wait()
        if self._stop_requested or r._shutting_down or r._closed:
            return
        r.fail(f"backend process exited unexpectedly with code {rc}")
        r.ready.clear()
        r.mark_unclean()
        if r._server is not None:
            r._server.should_exit = True

    def stop_backend(self) -> None:
        with self._stop_lock:
            self._stop_requested = True
            proc = self.proc
            if proc is None:
                return
            if proc.poll() is not None:
                if proc.returncode not in (0, None):
                    self.runner.mark_unclean()
                return
            grace_s = _backend_stop_grace_s(self.stop_grace_s)
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    return
                except OSError:
                    proc.terminate()
            else:
                proc.terminate()
            try:
                rc = proc.wait(timeout=grace_s)
                if rc not in (0, None):
                    self.runner.mark_unclean()
            except subprocess.TimeoutExpired:
                self.runner.mark_unclean()
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except OSError:
                        proc.kill()
                else:
                    proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass


class CliJobAdapter:
    """Bridges image/edit/video/music endpoints to a real CLI harness or Python worker."""

    def __init__(self, runner: Runner, *, modality: str, cmd_env_var: str,
                 script_candidates: list[Path | str] | None = None,
                 default_out_ext: str = "png", default_mime: str = "image/png",
                 warmup_fn: Callable[[], None] | None = None):
        self.runner = runner
        self.modality = modality
        self.cmd_env_var = cmd_env_var
        self.script_candidates = list(script_candidates or [])
        self.default_out_ext = default_out_ext
        self.default_mime = default_mime
        self.warmup_fn = warmup_fn
        self._lock = asyncio.Lock()
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self.runner.on_shutdown(self.terminate_active)
        self.runner.on_close(self.terminate_active)

    @staticmethod
    def _signal_proc(p: asyncio.subprocess.Process, sig: int) -> None:
        if p.returncode is not None:
            return
        if os.name == "posix":
            try:
                os.killpg(p.pid, sig)
                return
            except ProcessLookupError:
                return
            except OSError:
                pass
        try:
            if sig == getattr(signal, "SIGKILL", 9):
                p.kill()
            else:
                p.terminate()
        except ProcessLookupError:
            pass

    def terminate_active(self) -> None:
        for jid, p in list(self._active_procs.items()):
            self.runner._cancelled_jobs.add(jid)
            self._signal_proc(p, signal.SIGTERM)
            if p.returncode is None:
                def _escalate(proc=p):
                    time.sleep(5.0)
                    if proc.returncode is None:
                        self._signal_proc(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
                threading.Thread(target=_escalate, daemon=True).start()

    def load(self, r: Runner) -> None:
        cmd = _resolve_command(self.cmd_env_var, self.script_candidates)
        if not cmd:
            msg = (f"No harness configured for {r.name}: set {self.cmd_env_var} or place harness script at "
                   f"{', '.join(str(x) for x in self.script_candidates) or 'runtime/harness'}")
            r.fail(msg)
            raise RuntimeError(msg)
        r.phase("opening", 0.2, f"cards {env_cards() or 'host'}")
        if self.warmup_fn:
            r.phase("warmup", 0.7, "warming up kernels")
            self.warmup_fn()
        r.phase("loading", 0.9, f"harness ready ({Path(cmd[-1]).name})")

    async def execute_job(self, body: dict[str, Any], job_id: str | None = None) -> dict[str, Any]:
        jid = job_id or str(body.get("_job_id") or uuid.uuid4().hex[:12])
        cmd = _resolve_command(self.cmd_env_var, self.script_candidates)
        if not cmd:
            raise RuntimeError(f"missing {self.cmd_env_var} or harness script")
        self.runner.job_start(jid, total_steps=4, detail="queued for card harness")
        async with self._lock:
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                req_file = td_p / "request.json"
                out_file = td_p / f"output.{self.default_out_ext}"
                req_payload = {**body, "_output_path": str(out_file), "_job_id": jid}
                req_file.write_text(json.dumps(req_payload), encoding="utf-8")

                env = _tt_env(extra={
                    "MOATGATE_REQUEST_JSON": str(req_file),
                    "MOATGATE_OUTPUT_PATH": str(out_file),
                    "MOATGATE_JOB_ID": jid,
                })
                args = [*cmd, "--request", str(req_file), "--output", str(out_file)]
                self.runner.job_step(jid, 1, 4, "running card inference")
                sub_kw: dict[str, Any] = {}
                if os.name == "posix":
                    sub_kw["start_new_session"] = True
                proc = await asyncio.create_subprocess_exec(
                    *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **sub_kw,
                )
                self._active_procs[jid] = proc
                try:
                    assert proc.stdout is not None
                    while True:
                        if self.runner.job_cancelled(jid) or self.runner._shutting_down:
                            self._signal_proc(proc, signal.SIGTERM)
                            try:
                                await asyncio.wait_for(proc.wait(), timeout=5.0)
                            except asyncio.TimeoutError:
                                self._signal_proc(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
                                await proc.wait()
                            raise asyncio.CancelledError("cancelled by Moatgate")
                        try:
                            line_b = await asyncio.wait_for(proc.stdout.readline(), timeout=0.3)
                        except asyncio.TimeoutError:
                            continue
                        if not line_b:
                            break
                        line = line_b.decode("utf-8", errors="replace").rstrip()
                        self.runner.log(line)
                        if line.startswith("MOATGATE_PROGRESS "):
                            parts = line.split(" ", 2)
                            if "/" in parts[1]:
                                s_str, t_str = parts[1].split("/", 1)
                                if s_str.isdigit() and t_str.isdigit():
                                    self.runner.job_step(jid, int(s_str), int(t_str),
                                                         parts[2] if len(parts) > 2 else "")
                    rc = await proc.wait()
                    if rc != 0:
                        raise RuntimeError(f"harness exited with status {rc}")
                finally:
                    self._active_procs.pop(jid, None)

                if not out_file.is_file():
                    raise RuntimeError(f"harness did not write {out_file.name}")
                raw = out_file.read_bytes()
                self.runner.job_done(jid)
                b64 = base64.b64encode(raw).decode("ascii")
                if self.modality in ("image", "image_edit"):
                    return {"created": int(time.time()), "data": [{"b64_json": b64,
                                                                   "revised_prompt": body.get("prompt", "")}]}
                out_payload: dict[str, Any] = {
                    "b64_data": b64,
                    "mime_type": self.default_mime,
                    "ext": self.default_out_ext,
                    "ai_generated": True,
                    "fake": False,
                }
                meta_file = Path(f"{out_file}.meta.json")
                if meta_file.is_file():
                    try:
                        meta_obj = json.loads(meta_file.read_text(encoding="utf-8"))
                        if isinstance(meta_obj, dict):
                            for mk in ("width", "height", "frames", "fps", "duration_s", "seed", "task", "timings"):
                                if mk in meta_obj and meta_obj[mk] is not None:
                                    out_payload[mk] = meta_obj[mk]
                    except ValueError:
                        pass
                poster_file = Path(f"{out_file}.poster.png")
                if poster_file.is_file():
                    out_payload["poster_b64"] = base64.b64encode(poster_file.read_bytes()).decode("ascii")
                return out_payload
