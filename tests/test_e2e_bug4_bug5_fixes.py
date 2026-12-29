"""Regression tests for day-1 E2E Bugs #4 (orphaned backend leak) and #5 (fake smoke defeats cold-build serialization)."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from moatgate.control.controller import Switch, _has_warm_cache
from moatgate.control.plans import Plan
from moatgate.control.supervisor import Instance, cache_key
from moatgate_runner import Runner
from moatgate_runner.bridge import DEFAULT_BACKEND_STOP_GRACE_S, HttpBridgeAdapter, _backend_stop_grace_s


# ---------------------------------------------------------------------------
# Bug #4: HttpBridgeAdapter.stop_backend() SIGTERM -> SIGKILL escalation
# ---------------------------------------------------------------------------


def test_bug4_stop_grace_env_and_default(monkeypatch):
    monkeypatch.delenv("MOATGATE_BACKEND_STOP_GRACE_S", raising=False)
    assert DEFAULT_BACKEND_STOP_GRACE_S == 8.0
    assert _backend_stop_grace_s() == 8.0

    monkeypatch.setenv("MOATGATE_BACKEND_STOP_GRACE_S", "3.5")
    assert _backend_stop_grace_s() == 3.5

    monkeypatch.setenv("MOATGATE_BACKEND_STOP_GRACE_S", "not-a-number")
    assert _backend_stop_grace_s() == 8.0

    assert _backend_stop_grace_s(0.01) == 0.1
    assert _backend_stop_grace_s(1.25) == 1.25


def test_bug4_stop_backend_sigkills_sigterm_ignoring_group(monkeypatch, tmp_path):
    """Verify stop_backend() escalates SIGTERM -> SIGKILL on the child process group within grace."""
    events: list[tuple] = []
    sigkill = getattr(signal, "SIGKILL", 9)

    class StubProc:
        pid = 42424

        def __init__(self):
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            events.append(("terminate",))

        def kill(self):
            events.append(("kill",))
            self.returncode = -sigkill

        def wait(self, timeout=None):
            events.append(("wait", timeout))
            if self.returncode is None:
                raise subprocess.TimeoutExpired(cmd="serve.sh", timeout=timeout)
            return self.returncode

    proc = StubProc()

    def fake_killpg(pgid, sig):
        events.append(("killpg", pgid, sig))
        if sig == sigkill:
            proc.returncode = -sigkill

    r = Runner("test-bug4-mock")
    hb = HttpBridgeAdapter(r, cmd_env_var="MOATGATE_TEST_UNUSED")
    hb.proc = proc

    monkeypatch.setenv("MOATGATE_BACKEND_STOP_GRACE_S", "0.5")
    monkeypatch.setattr("moatgate_runner.bridge.os.name", "posix")
    monkeypatch.setattr("moatgate_runner.bridge.os.killpg", fake_killpg, raising=False)
    monkeypatch.setattr("moatgate_runner.bridge.signal.SIGKILL", sigkill, raising=False)

    hb.stop_backend()
    assert events == [
        ("killpg", 42424, signal.SIGTERM),
        ("wait", 0.5),
        ("killpg", 42424, sigkill),
        ("wait", 5),
    ]
    assert proc.poll() == -sigkill

    # Idempotent second call must not signal again
    hb.stop_backend()
    assert len(events) == 4


def test_bug4_stop_backend_real_subprocess_reaped_within_grace(tmp_path):
    """Real subprocess test: on POSIX ignores SIGTERM and spawns a grandchild; must be reaped fast."""
    if os.name == "posix":
        child_pid_file = tmp_path / "grandchild.pid"
        script = tmp_path / "stub_hung_backend.py"
        script.write_text(
            "import signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "gc = subprocess.Popen([sys.executable, '-c', "
            "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
            f"open({str(child_pid_file)!r}, 'w').write(str(gc.pid))\n"
            "while True:\n"
            "    time.sleep(1)\n",
            encoding="utf-8",
        )
        r = Runner("test-bug4-posix")
        hb = HttpBridgeAdapter(r, cmd_env_var="MOATGATE_TEST_UNUSED", stop_grace_s=0.4)
        hb.proc = subprocess.Popen(
            [sys.executable, str(script)],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 5.0
        while not child_pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        gc_pid = int(child_pid_file.read_text().strip())

        t0 = time.monotonic()
        hb.stop_backend()
        elapsed = time.monotonic() - t0

        assert hb.proc.poll() is not None
        assert elapsed < 3.0, f"stop_backend took {elapsed:.2f}s (expected < 3.0s)"
        # Grandchild in the same process group must also be dead
        with pytest.raises(ProcessLookupError):
            os.kill(gc_pid, 0)
    else:
        script = tmp_path / "stub_sleep_backend.py"
        script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        r = Runner("test-bug4-win")
        hb = HttpBridgeAdapter(r, cmd_env_var="MOATGATE_TEST_UNUSED", stop_grace_s=0.4)
        hb.proc = subprocess.Popen(
            [sys.executable, str(script)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        t0 = time.monotonic()
        hb.stop_backend()
        elapsed = time.monotonic() - t0
        assert hb.proc.poll() is not None
        assert elapsed < 3.0


# ---------------------------------------------------------------------------
# Bug #5: Fake smoke test must not defeat serialized cold-build detection
# ---------------------------------------------------------------------------


def test_bug5_has_warm_cache_semantics(tmp_path):
    cdir = tmp_path / "plugin" / "1card-abcdef012345"

    # Missing dir -> cold
    assert not _has_warm_cache(cdir, fake=False)
    assert not _has_warm_cache(cdir, fake=True)

    # Empty dir -> cold
    cdir.mkdir(parents=True)
    assert not _has_warm_cache(cdir, fake=False)
    assert not _has_warm_cache(cdir, fake=True)

    # Empty nested subdir + 0-byte file -> still cold
    (cdir / "nested").mkdir()
    (cdir / "nested" / "empty.bin").write_bytes(b"")
    assert not _has_warm_cache(cdir, fake=False)

    # Fake/smoke-only markers -> cold in real mode, warm in fake mode
    (cdir / ".fake_cache_built").write_text("2026-12-27T00:00:00", encoding="utf-8")
    (cdir / ".fake_fail_count").write_text("1", encoding="utf-8")
    assert not _has_warm_cache(cdir, fake=False)
    assert _has_warm_cache(cdir, fake=True)

    # Real non-empty cache file -> warm in both modes
    (cdir / "nested" / "L0.gu.bin").write_bytes(b"\x01\x02\x03\x04")
    assert _has_warm_cache(cdir, fake=False)
    assert _has_warm_cache(cdir, fake=True)


def test_bug5_run_smoke_does_not_create_real_cache_dir(client, admin):
    """run_smoke() must isolate MOATGATE_CACHE_DIR in a temp dir so /data/cache/<plugin> stays clean."""
    core = client.app.state.core
    plugin_cache_root = core.settings.cache_dir / "fake-chat"
    assert not plugin_cache_root.exists()

    res = client.portal.call(core.store.run_smoke, "fake-chat", "admin")
    assert res["ok"], res
    assert not plugin_cache_root.exists(), (
        f"run_smoke polluted real cache dir: {list(plugin_cache_root.rglob('*'))}"
    )


def test_bug5_empty_cache_dir_still_serialized_as_cold_build(client):
    """Empty cache dirs (or smoke-only markers in real mode) must still serialize _bring_up()."""
    core = client.app.state.core
    ctl = core.controller
    ctl.settings.fake = False  # verify real-mode cold-build detection

    p_chat = core.registry.get("fake-chat")
    p_tts = core.registry.get("fake-tts")
    t_chat = p_chat.manifest.topology("1card")
    t_tts = p_tts.manifest.topology("card")

    inst_chat = Instance(plugin=p_chat, topology=t_chat, cards=[0])
    inst_tts = Instance(plugin=p_tts, topology=t_tts, cards=[1])

    # Create empty cache dir for chat and smoke-only marker dir for tts
    chat_cache = ctl.settings.cache_dir / p_chat.id / cache_key(p_chat, t_chat)
    tts_cache = ctl.settings.cache_dir / p_tts.id / cache_key(p_tts, t_tts)
    chat_cache.mkdir(parents=True, exist_ok=True)
    tts_cache.mkdir(parents=True, exist_ok=True)
    (tts_cache / ".fake_cache_built").write_text("2026-12-27T00:00:00", encoding="utf-8")

    assert ctl._is_cold_build(inst_chat) is True
    assert ctl._is_cold_build(inst_tts) is True

    # Verify _start_all runs both strictly sequentially (max_concurrent == 1)
    active = 0
    max_active = 0

    async def fake_bring_up(sw, inst, inv, *, item=None):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        active -= 1
        return True

    orig_bring_up = ctl._bring_up
    ctl._bring_up = fake_bring_up
    try:
        sw = Switch(id="sw-cold-test", plan=Plan(assignments=[]), previous=None)
        results = asyncio.run(ctl._start_all(sw, [inst_chat, inst_tts], core.inventory))
        assert all(ok for _, ok in results)
        assert max_active == 1, f"cold builds ran concurrently (max_active={max_active})"

        # Now populate real non-empty cache files -> both should run in parallel (max_active == 2)
        (chat_cache / "weights.bin").write_bytes(b"real-cache-data")
        (tts_cache / "weights.bin").write_bytes(b"real-cache-data")
        assert ctl._is_cold_build(inst_chat) is False
        assert ctl._is_cold_build(inst_tts) is False

        active = 0
        max_active = 0
        results_warm = asyncio.run(ctl._start_all(sw, [inst_chat, inst_tts], core.inventory))
        assert all(ok for _, ok in results_warm)
        assert max_active == 2, f"warm builds did not run in parallel (max_active={max_active})"
    finally:
        ctl._bring_up = orig_bring_up
        ctl.settings.fake = True


def test_bug4_sigkill_escalation_suppresses_close_marker(capsys):
    """P1 regression: SIGKILL escalation in stop_backend() marks runner unclean so MOATGATE_CLOSED is not printed."""
    import subprocess
    from moatgate_runner import Runner
    from moatgate_runner.bridge import HttpBridgeAdapter

    r = Runner("test-unclean")
    ad = HttpBridgeAdapter(r, cmd_env_var="UNUSED", stop_grace_s=0.1)

    class _HungProc:
        pid = 999999
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            pass

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            if self.returncode is None:
                raise subprocess.TimeoutExpired(cmd="hung", timeout=timeout or 0.1)
            return self.returncode

    ad.proc = _HungProc()
    r.close()
    captured = capsys.readouterr()
    assert r._unclean is True
    assert r.close_marker not in captured.out


def test_bug5_native_and_ttlogs_dirs_do_not_mark_cache_warm(tmp_path):
    """P2 regression: serve.sh precompiling native/*.so or creating ttlogs_* before weight load stays cold."""
    from moatgate.control.controller import _has_warm_cache

    cdir = tmp_path / "cache"
    (cdir / "native").mkdir(parents=True)
    (cdir / "native" / "libple_fast.so").write_bytes(b"\x7fELF" * 16)
    (cdir / "ttlogs_8091").mkdir(parents=True)
    (cdir / "ttlogs_8091" / "run.log").write_text("starting...\n")
    assert _has_warm_cache(cdir, fake=False) is False

    (cdir / "bf4bf8_uni").mkdir()
    (cdir / "bf4bf8_uni" / "L00_gu.bin").write_bytes(b"weights")
    assert _has_warm_cache(cdir, fake=False) is True


def test_backend_crash_watchdog_fails_runner_and_exits():
    """A backend that dies on its own must fail the runner (no endless 500s from a dead port)."""
    from moatgate_runner import Runner
    from moatgate_runner.bridge import HttpBridgeAdapter

    r = Runner("test-crash")
    ad = HttpBridgeAdapter(r, cmd_env_var="UNUSED", stop_grace_s=0.1)
    r.set_ready()

    class _Srv:
        should_exit = False

    r._server = _Srv()

    class _DeadProc:
        returncode = 1

        def wait(self, timeout=None):
            return 1

        def poll(self):
            return 1

    ad.proc = _DeadProc()
    ad._watch_backend(r)
    assert not r.ready.is_set()
    assert r.state["phase"] == "failed"
    assert r._unclean is True
    assert r._server.should_exit is True
