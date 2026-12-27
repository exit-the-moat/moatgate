"""``moatgate_runner``: the boilerplate every plugin adapter needs (plan section 3, "Adapter").

A runner is a process that listens on the address the supervisor passes in ``MOATGATE_SOCKET`` and implements:

| Endpoint            | Purpose                                                                      |
|---------------------|------------------------------------------------------------------------------|
| ``GET /health``     | process alive; ``{phase, progress, detail}`` while loading                    |
| ``GET /ready``      | 200 only after warm-up finished (the health check of a switch, plan section 4)|
| the API routes      | OpenAI-shaped, streaming where the route streams                              |
| ``GET /metrics``    | optional                                                                      |
| ``POST /shutdown``  | graceful stop request (same as SIGTERM; used where signals can't be sent)     |
| SIGTERM             | finish/abort in-flight work, close the device, print the close marker, exit   |

``MOATGATE_SOCKET`` is ``unix:/path/to.sock`` or ``tcp:127.0.0.1:PORT`` (DECISIONS.md D-06: TCP on loopback is the
default because it works on every OS the fake mode runs on; the plan allows it, section 3 "27B DFlash2").

Usage::

    from moatgate_runner import Runner
    r = Runner("my-plugin")

    @r.app.post("/v1/chat/completions")
    async def chat(body: dict): ...

    def load(r):                     # runs in a thread; report phases, then return to mark ready
        r.phase("loading", 0.5, "weights")
        ...
    r.on_close(lambda: device.close())
    r.run(load)
"""

from __future__ import annotations

import atexit
import os
import signal
import sys
import threading
import time
import traceback
from typing import Callable

CONTRACT_VERSION = 1
DEFAULT_CLOSE_MARKER = "MOATGATE_CLOSED"


class Runner:
    def __init__(self, name: str, close_marker: str = DEFAULT_CLOSE_MARKER):
        from fastapi import FastAPI
        from fastapi.responses import JSONResponse

        self.name = name
        self.close_marker = close_marker
        self.state = {"phase": "starting", "progress": 0.0, "detail": "", "error": None}
        self.ready = threading.Event()
        self._close_hooks: list[Callable[[], None]] = []
        self._shutdown_hooks: list[Callable[[], None]] = []
        self._shutting_down = False
        self._closed = False
        self._unclean = False
        self._server = None
        self.app = FastAPI(title=f"moatgate runner {name}", docs_url=None, redoc_url=None)
        self.metrics: dict[str, float] = {}
        self.jobs: dict[str, dict] = {}
        self._cancelled_jobs: set[str] = set()

        @self.app.get("/health")
        async def health():
            return {**self.state, "ready": self.ready.is_set(), "contract": CONTRACT_VERSION, "pid": os.getpid()}

        @self.app.get("/ready")
        async def ready():
            if self.ready.is_set():
                return {"ready": True}
            return JSONResponse({"ready": False, **self.state}, status_code=503)

        @self.app.get("/metrics")
        async def metrics():
            return self.metrics

        @self.app.get("/jobs/{job_id}")
        async def get_job_status(job_id: str):
            j = self.jobs.get(job_id)
            if not j:
                return JSONResponse({"error": {"message": "job not found", "type": "not_found_error"}}, status_code=404)
            return j

        @self.app.post("/jobs/{job_id}/cancel")
        async def cancel_job(job_id: str):
            self._cancelled_jobs.add(job_id)
            if job_id in self.jobs:
                self.jobs[job_id].update(status="cancelled", detail="cancel requested", updated=time.time())
            self.log(f"job {job_id} cancel requested")
            return {"id": job_id, "cancelled": True}

        @self.app.post("/shutdown")
        async def shutdown():
            self.log("shutdown requested")
            self._shutting_down = True
            for fn in list(self._shutdown_hooks):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
            if self._server is not None:
                self._server.should_exit = True
            return {"ok": True}

    # ---- job progress & cancellation ----
    def job_start(self, job_id: str, total_steps: int = 4, detail: str = "starting") -> None:
        self.jobs[job_id] = {
            "id": job_id,
            "status": "running",
            "step": 0,
            "total_steps": total_steps,
            "progress": 0.0,
            "detail": detail,
            "updated": time.time(),
        }

    def job_step(self, job_id: str, step: int, total_steps: int, detail: str = "") -> None:
        prog = max(0.0, min(1.0, step / max(1, total_steps)))
        cur = self.jobs.setdefault(job_id, {"id": job_id})
        cur.update(
            status="running",
            step=step,
            total_steps=total_steps,
            progress=round(prog, 3),
            detail=detail or f"step {step}/{total_steps}",
            updated=time.time(),
        )

    def job_done(self, job_id: str, detail: str = "completed") -> None:
        if job_id in self.jobs:
            self.jobs[job_id].update(status="completed", progress=1.0, detail=detail, updated=time.time())

    def job_cancelled(self, job_id: str) -> bool:
        return job_id in self._cancelled_jobs

    # ---- reporting ----
    def log(self, msg: str) -> None:
        print(f"[{self.name}] {msg}", flush=True)

    def phase(self, phase: str, progress: float | None = None, detail: str = "") -> None:
        self.state.update(phase=phase, detail=detail)
        if progress is not None:
            self.state["progress"] = max(0.0, min(1.0, float(progress)))
        self.log(f"phase={phase} progress={self.state['progress']:.2f} {detail}".rstrip())

    def set_ready(self) -> None:
        self.state.update(phase="ready", progress=1.0, detail="")
        self.ready.set()
        self.log("READY")

    def fail(self, message: str) -> None:
        self.state.update(phase="failed", error=message, detail=message)
        self.log(f"FAILED: {message}")

    def on_close(self, fn: Callable[[], None]) -> None:
        self._close_hooks.append(fn)

    def on_shutdown(self, fn: Callable[[], None]) -> None:
        """Hooks called immediately on POST /shutdown (before uvicorn drains in-flight requests)."""
        self._shutdown_hooks.append(fn)

    # ---- run ----
    def run(self, load: Callable[["Runner"], None] | None = None, *, exit_on_load_failure: bool = True) -> None:
        import uvicorn

        addr = os.environ.get("MOATGATE_SOCKET", "tcp:127.0.0.1:0")
        kw: dict = {"log_level": "warning", "access_log": False, "lifespan": "off"}
        if addr.startswith("unix:"):
            kw["uds"] = addr[5:]
        else:
            host, port = addr[4:].rsplit(":", 1) if addr.startswith("tcp:") else ("127.0.0.1", addr)
            kw.update(host=host, port=int(port))
        config = uvicorn.Config(self.app, **kw)
        server = uvicorn.Server(config)
        self._server = server

        def _load():
            try:
                if load:
                    load(self)
                if self.state["phase"] != "failed":
                    if not (self._shutting_down or self._closed):
                        self.set_ready()
            except SystemExit as e:
                self.fail(f"load exited ({e.code})")
                if exit_on_load_failure:
                    server.should_exit = True
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                self.fail(f"{type(e).__name__}: {e}")
                if exit_on_load_failure:
                    server.should_exit = True

        atexit.register(self.close)
        threading.Thread(target=_load, name="load", daemon=True).start()
        self.log(f"listening on {addr}")
        try:
            server.run()  # returns on SIGTERM/SIGINT (uvicorn's handlers) or /shutdown
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            self.close()

    def mark_unclean(self) -> None:
        """Mark shutdown unclean so close() suppresses close_marker and triggers card reset."""
        self._unclean = True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Shield close hooks (e.g. HttpBridgeAdapter.stop_backend) from a late SIGTERM
        # arriving after uvicorn restores default signal handlers, so child process
        # groups are reliably SIGKILLed before the runner exits.
        if os.name == "posix" and threading.current_thread() is threading.main_thread():
            try:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            except (OSError, ValueError):
                pass
        clean = not self._unclean
        for fn in self._close_hooks:
            try:
                fn()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                clean = False
        if self._unclean:
            clean = False
        if clean and os.environ.get("MOATGATE_FAKE_UNCLEAN_STOP") != "1":
            print(self.close_marker, flush=True)
        sys.stdout.flush()


def env_cards() -> list[int]:
    v = os.environ.get("MOATGATE_CARDS", "")
    return [int(x) for x in v.split(",") if x.strip()]


def fake_sleep(seconds: float) -> None:
    time.sleep(seconds * float(os.environ.get("MOATGATE_FAKE_SPEED", "1.0")))
