"""Runner supervisor: one subprocess per workload instance (plan section 2, "Runner supervisor").

Each runner gets its own env (``TT_VISIBLE_DEVICES``, cache dir, socket address), its own process group, and its
stdout/stderr captured to ``/data/logs/<instance>/<start>.log`` plus an in-memory tail for the UI. Log lines are
matched against the manifest's phase regexes, its close marker and the known device-open failure signatures.

Subprocesses are plain ``subprocess.Popen`` with a reader thread (not asyncio subprocesses) so the supervisor works
under any event loop, including uvicorn's on Windows (DECISIONS.md D-08).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

from ..config import Settings
from ..db import DB
from ..env_util import clean_subprocess_env
from ..plugins.manifest import Topology
from ..plugins.registry import Plugin

log = logging.getLogger("moatgate.supervisor")
FAKE_CLOSE_MARKER = "MOATGATE_CLOSED"
GENERIC_FAKES = {"chat", "tts", "stt", "image", "video", "music"}
# Built-in Blackhole / tt-metal device-open & fabric-sync failure patterns merged with every plugin's manifest patterns.
BUILTIN_OPEN_FAILURE_PATTERNS = (
    r"Timed out while waiting for active ethernet core",
    r"wait_for_fabric_router_sync",
    r"(?i)fabric\s+router\s+sync",
    r"(?i)failed to open device",
)


def instance_key(plugin_id: str, topology: str, cards: list[int]) -> str:
    return f"{plugin_id}:{topology}:{'+'.join(map(str, cards)) if cards else 'cpu'}"


def cache_key(plugin: Plugin, topo: Topology) -> str:
    """plugin version + tt-metal tree + mesh layout (plan section 2: cache-key)."""
    m = plugin.manifest
    raw = f"{m.version}|{m.runtime.tt_metal}|{topo.name}|{topo.cards}|{topo.mesh}"
    return f"{topo.name}-{hashlib.sha256(raw.encode()).hexdigest()[:12]}"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@dataclass
class Instance:
    plugin: Plugin
    topology: Topology
    cards: list[int]
    cpus: list[int] | None = None
    extra_env: dict[str, str] = field(default_factory=dict)
    state: str = "pending"
    phase: str = "pending"
    progress: float = 0.0
    detail: str = ""
    proc: subprocess.Popen | None = None
    port: int | None = None
    log_path: Path | None = None
    tail: deque = field(default_factory=lambda: deque(maxlen=500))
    started_at: float | None = None
    ready_at: float | None = None
    clean_close: bool = False
    open_failure: bool = False
    cache_built: bool = False
    attempts: int = 0
    reset_retried: bool = False
    fail_reason: str = ""
    # admission control (gateway)
    accepting: bool = False
    inflight: int = 0
    waiting: int = 0
    _sem: asyncio.Semaphore | None = None
    _listeners: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = field(default_factory=list)
    fake_mode: bool = False
    _log_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _log_fp: Any = field(default=None, repr=False)
    _compiled_close: re.Pattern | None = field(default=None, repr=False)
    _compiled_open_failure: list[re.Pattern] = field(default_factory=list, repr=False)
    _compiled_phases: list[tuple[re.Pattern, str]] = field(default_factory=list, repr=False)

    @property
    def key(self) -> str:
        return instance_key(self.plugin.id, self.topology.name, self.cards)

    @property
    def model_names(self) -> list[str]:
        return self.plugin.manifest.names_of(self.topology)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def sem(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.topology.max_concurrency)
        return self._sem

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def to_dict(self) -> dict[str, Any]:
        m = self.plugin.manifest
        return {
            "key": self.key, "plugin": m.id, "plugin_version": m.version, "display_name": m.display_name,
            "modality": m.modality, "topology": self.topology.name, "cards": self.cards, "state": self.state,
            "phase": self.phase, "progress": round(self.progress, 3), "detail": self.detail,
            "model_names": self.model_names, "api": m.api, "started_at": self.started_at, "ready_at": self.ready_at,
            "accepting": self.accepting, "inflight": self.inflight, "waiting": self.waiting,
            "max_concurrency": self.topology.max_concurrency, "queue_depth": self.topology.queue_depth,
            "context": self.topology.context, "pid": self.proc.pid if self.proc else None,
            "attempts": self.attempts,
        }

    # ---- log fan-out ----
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._listeners.append((asyncio.get_running_loop(), q))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._listeners = [(l, x) for l, x in self._listeners if x is not q]

    def _emit(self, line: str) -> None:
        for loop, q in list(self._listeners):
            try:
                loop.call_soon_threadsafe(q.put_nowait, line)
            except Exception:  # noqa: BLE001 - full queue or closed loop: drop the line for that listener
                pass


class Supervisor:
    def __init__(self, settings: Settings, db: DB):
        self.settings = settings
        self.db = db
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(5.0))

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ start
    def _entry(self, inst: Instance, *, fake: bool | None = None) -> list[str]:
        m = inst.plugin.manifest
        is_fake = self.settings.fake if fake is None else fake
        if is_fake:
            if not m.fake:
                raise RuntimeError(f"plugin '{m.id}' has no fake mode (fake: false in its manifest)")
            if m.runtime.fake_entry:
                entry = list(m.runtime.fake_entry)
            elif m.modality in GENERIC_FAKES:
                entry = [sys.executable, "-m", "moatgate_runner.fakes", "--modality", m.modality]
            else:
                raise RuntimeError(f"no generic fake runner for modality '{m.modality}'")
        else:
            # TODO(phase 1a/2): run with the tt-metal tree's Python env (runtime.tt_metal) instead of ours.
            entry = list(m.runtime.entry)
        if entry and entry[0] in ("python", "python3"):
            entry[0] = sys.executable
        return entry

    def _env(self, inst: Instance, *, fake: bool | None = None) -> dict[str, str]:
        s = self.settings
        m = inst.plugin.manifest
        is_fake = s.fake if fake is None else fake
        env = clean_subprocess_env()
        cache = s.cache_dir / m.id / cache_key(inst.plugin, inst.topology)
        src = str(Path(__file__).resolve().parents[2])  # src/ (moatgate_runner)
        env.update({
            "MOATGATE_SOCKET": f"tcp:127.0.0.1:{inst.port}",
            "MOATGATE_CARDS": ",".join(map(str, inst.cards)),
            "TT_VISIBLE_DEVICES": ",".join(map(str, inst.cards)),
            "MOATGATE_TOPOLOGY": inst.topology.name,
            "MOATGATE_PLUGIN_ID": m.id,
            "MOATGATE_MODEL_NAMES": ",".join(inst.model_names),
            "MOATGATE_MODEL_PATHS": os.pathsep.join(str(s.models_dir / f"{w.repo}@{w.revision}")
                                                    for w in m.weights_of(inst.topology)),
            "MOATGATE_CACHE_DIR": str(cache),
            "MOATGATE_MODELS_DIR": str(s.models_dir),
            "MOATGATE_OUTPUTS_DIR": str(s.outputs_dir),
            "MOATGATE_FAKE": "1" if is_fake else "0",
            "MOATGATE_FAKE_SPEED": str(s.fake_speed),
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": os.pathsep.join([str(inst.plugin.path), src, env.get("PYTHONPATH", "")]).rstrip(os.pathsep),
        })
        if not inst.cards:
            env.pop("TT_VISIBLE_DEVICES", None)
        if isinstance(inst.topology.cpu_threads, (int, float)):  # CPU thread limit from the manifest
            n = str(int(inst.topology.cpu_threads))
            env.update({"MOATGATE_CPU_THREADS": n, "OMP_NUM_THREADS": n})
        env.update(inst.topology.env)
        env.update(inst.extra_env)
        return env

    @staticmethod
    def _compile_patterns(inst: Instance) -> None:
        rt = inst.plugin.manifest.runtime
        try:
            inst._compiled_close = re.compile(rt.close_marker)
        except re.error:
            inst._compiled_close = None
        inst._compiled_open_failure = []
        for sig in (*rt.open_failure, *BUILTIN_OPEN_FAILURE_PATTERNS):
            try:
                inst._compiled_open_failure.append(re.compile(sig))
            except re.error:
                continue
        inst._compiled_phases = []
        for ph in rt.phases:
            try:
                inst._compiled_phases.append((re.compile(ph.match), ph.phase))
            except re.error:
                continue

    def start(self, inst: Instance, *, fake: bool | None = None) -> None:
        is_fake = self.settings.fake if fake is None else fake
        inst.fake_mode = is_fake
        inst.port = free_port()
        inst.attempts += 1
        inst.state = inst.phase = "starting"
        inst.progress, inst.detail = 0.0, ""
        inst.clean_close = inst.open_failure = False
        inst.started_at, inst.ready_at = time.time(), None
        self._compile_patterns(inst)
        logdir = self.settings.logs_dir / inst.key.replace(":", "_").replace("+", "-")
        logdir.mkdir(parents=True, exist_ok=True)
        inst.log_path = logdir / time.strftime("%Y%m%d-%H%M%S.log")
        entry = self._entry(inst, fake=is_fake)
        kw: dict[str, Any] = {}
        if os.name == "posix":
            kw["start_new_session"] = True
            if inst.cpus and hasattr(os, "sched_setaffinity"):
                cpus = set(inst.cpus)
                kw["preexec_fn"] = lambda: os.sched_setaffinity(0, cpus)  # noqa: E731
        else:
            kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        with inst._log_lock:
            if inst._log_fp is not None:
                try:
                    inst._log_fp.close()
                except OSError:
                    pass
            inst._log_fp = open(inst.log_path, "a", encoding="utf-8", buffering=1)
        self._line(inst, f"[moatgate] start attempt {inst.attempts}: {' '.join(entry)} "
                         f"(cards {inst.cards or 'CPU'})")
        try:
            inst.proc = subprocess.Popen(
                entry, cwd=str(inst.plugin.path), env=self._env(inst, fake=is_fake), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                encoding="utf-8", errors="replace", bufsize=1, **kw,
            )
        except Exception:
            with inst._log_lock:
                if inst._log_fp is not None:
                    try:
                        inst._log_fp.close()
                    except OSError:
                        pass
                    inst._log_fp = None
            raise
        t = threading.Thread(target=self._reader, args=(inst, inst.proc), daemon=True,
                             name=f"log-{inst.key}")
        inst._reader_thread = t  # type: ignore[attr-defined]
        t.start()

    def _reader(self, inst: Instance, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                self._line(inst, line.rstrip("\n"))
            code = proc.wait()
            self._line(inst, f"[moatgate] process exited with code {code}")
        finally:
            with inst._log_lock:
                if inst._log_fp is not None:
                    try:
                        inst._log_fp.close()
                    except OSError:
                        pass
                    inst._log_fp = None

    def _line(self, inst: Instance, line: str) -> None:
        inst.tail.append(line)
        if inst.log_path:
            with inst._log_lock:
                try:
                    if inst._log_fp is not None:
                        inst._log_fp.write(line + "\n")
                    else:
                        with open(inst.log_path, "a", encoding="utf-8") as f:
                            f.write(line + "\n")
                except OSError:
                    pass
        if (inst._compiled_close and inst._compiled_close.search(line)) or (
            (inst.fake_mode or self.settings.fake) and FAKE_CLOSE_MARKER in line
        ):
            inst.clean_close = True
        if any(pat.search(line) for pat in inst._compiled_open_failure):
            inst.open_failure = True
        for pat, ph_name in inst._compiled_phases:
            if pat.search(line):
                inst.phase = ph_name
        inst._emit(line)

    # ------------------------------------------------------------------ readiness = health check
    async def wait_ready(self, inst: Instance, timeout_s: float, on_progress: Callable[[], None] | None = None,
                         *, fake: bool | None = None) -> str:
        """Poll /health and /ready. Returns "ready", "open_failure" or "failed"."""
        deadline = time.monotonic() + timeout_s
        is_fake = inst.fake_mode if fake is None else fake
        interval = 0.1 if is_fake else 1.0
        while time.monotonic() < deadline:
            if not inst.alive():
                await asyncio.sleep(0.2)  # let the reader thread drain the last lines
                return "open_failure" if inst.open_failure else "failed"
            try:
                h = (await self._http.get(inst.base_url + "/health")).json()
                inst.phase = h.get("phase", inst.phase)
                inst.progress = float(h.get("progress", inst.progress))
                inst.detail = h.get("detail", "")
                if inst.phase == "cache_build":
                    inst.cache_built = True
                if inst.phase in ("cache_build", "loading", "warmup", "opening"):
                    inst.state = inst.phase
                if h.get("phase") == "failed":
                    return "open_failure" if inst.open_failure else "failed"
                if h.get("ready"):
                    r = await self._http.get(inst.base_url + "/ready")
                    if r.status_code == 200:
                        inst.state = inst.phase = "ready"
                        inst.progress = 1.0
                        inst.ready_at = time.time()
                        return "ready"
            except (httpx.HTTPError, ValueError):
                pass  # not listening yet
            if inst.open_failure:
                return "open_failure"
            if on_progress:
                on_progress()
            await asyncio.sleep(interval)
        inst.detail = f"not ready after {timeout_s:.0f} s"
        return "failed"

    # ------------------------------------------------------------------ stop
    async def stop(self, inst: Instance, timeout_s: float | None = None) -> bool:
        """SIGTERM (or POST /shutdown where signals can't be sent), wait for exit and the close marker, then
        SIGKILL after the timeout. Returns True for a clean close."""
        timeout_s = timeout_s if timeout_s is not None else self.settings.stop_timeout_s
        proc = inst.proc
        if proc is None:
            inst.state = "stopped_clean"
            return True
        inst.state = "stopping"
        inst.accepting = False
        if proc.poll() is None:
            shutdown_ok = False
            if inst.port:
                try:
                    await self._http.post(inst.base_url + "/shutdown", timeout=2.0)
                    shutdown_ok = True
                except httpx.HTTPError:
                    shutdown_ok = False
            # Leave comfortable headroom over HttpBridgeAdapter.stop_backend() (default 8s grace + 5s reap)
            # while still reserving post-SIGTERM time within timeout_s before SIGKILL.
            grace = min(20.0, timeout_s * 0.6) if shutdown_ok else 0.0
            if grace > 0:
                try:
                    await asyncio.wait_for(asyncio.to_thread(proc.wait), grace)
                except asyncio.TimeoutError:
                    pass
            if proc.poll() is None:
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                else:
                    proc.terminate()
                try:
                    await asyncio.wait_for(asyncio.to_thread(proc.wait), max(1.0, timeout_s - grace))
                except asyncio.TimeoutError:
                    self._line(inst, f"[moatgate] no exit after {timeout_s:.0f} s: SIGKILL")
                    if os.name == "posix":
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except OSError:
                            proc.kill()
                    else:
                        proc.kill()
                    await asyncio.to_thread(proc.wait)
        rt = getattr(inst, "_reader_thread", None)
        if rt is not None:
            await asyncio.to_thread(rt.join, 2.0)
        else:
            await asyncio.sleep(0.1)  # reader thread: last lines (the close marker)
        clean = inst.clean_close
        inst.state = "stopped_clean" if clean else "stopped_unclean"
        self._line(inst, f"[moatgate] {inst.state}")
        return clean

    # ------------------------------------------------------------------ reset
    async def reset(self, cards: list[int]) -> tuple[bool, str]:
        """Reset a linked card group. Fake: a short pause. Real: `tt-smi -r <cards>` (phase 0 must verify that it
        works from inside the container and which reset scope is safe, plan section 4)."""
        self.db.event("cards.reset", {"cards": cards, "fake": self.settings.fake})
        if self.settings.fake:
            await asyncio.sleep(1.0 * self.settings.fake_speed)
            return True, f"fake reset of cards {cards}"
        cmd = ["tt-smi", "-r", *map(str, cards)]
        try:
            p = await asyncio.to_thread(
                subprocess.run, cmd, capture_output=True, text=True, timeout=300, env=clean_subprocess_env()
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"{' '.join(cmd)}: {e}"
        return p.returncode == 0, (p.stdout + p.stderr)[-2000:]
