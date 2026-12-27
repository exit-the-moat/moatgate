"""Regression tests for QA bugs BUG-04, BUG-05, BUG-10, BUG-11, BUG-12, BUG-13."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from moatgate.app import create_app
from moatgate.control.inventory import _parse_links, detect_inventory
from moatgate.control.plans import Plan
from moatgate.plugins.manifest import Licence, Runtime
from moatgate_runner import Runner
from moatgate_runner.bridge import CliJobAdapter

from conftest import ADMIN_PW, make_settings
from helpers import CHAT1, TTS1, apply, download_all, wait_switch


def _write_plugin(root: Path, pid: str, data: dict) -> Path:
    d = root / pid
    d.mkdir(parents=True, exist_ok=True)
    (d / "moatgate.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return d


def _admin_headers(client: TestClient) -> dict[str, str]:
    assert client.post("/api/auth/login", json={"password": ADMIN_PW}).status_code == 200
    r = client.post("/api/keys", json={"name": "qa-admin", "scopes": {"admin": True}},
                    headers={"x-moatgate-csrf": "1"})
    assert r.status_code == 201, r.text
    client.cookies.clear()
    return {"Authorization": f"Bearer {r.json()['key']}"}


def test_bug04_card_links_env_override_and_parse(monkeypatch):
    # Verify ring, pair, and explicit specs
    ring4 = _parse_links("ring", 4)
    assert [(l.a, l.b) for l in ring4] == [(0, 1), (1, 2), (2, 3), (3, 0)]
    pair4 = _parse_links("pair", 4)
    assert [(l.a, l.b) for l in pair4] == [(0, 1), (2, 3)]
    custom = _parse_links("0-3,3-1,1-2,2-0", 4)
    assert [(l.a, l.b) for l in custom] == [(0, 3), (3, 1), (1, 2), (2, 0)]
    suffixed = _parse_links("0-3:2c,3-1:4,1-2,2-0", 4)
    assert [(l.a, l.b, l.channels) for l in suffixed] == [(0, 3, 2), (3, 1, 4), (1, 2, None), (2, 0, None)]
    with pytest.raises(ValueError):
        _parse_links("0-3:bad", 4)

    # Verify detect_inventory applies MOATGATE_CARD_LINKS when tt-smi omits links
    sample_ttsmi = json.dumps({
        "device_info": [
            {"board_info": {"board_type": "p150a", "pcie_speed": 3, "pcie_width": "16"}},
            {"board_info": {"board_type": "p150a", "pcie_speed": 3, "pcie_width": "16"}},
        ]
    })

    class FakeProc:
        returncode = 0
        stdout = sample_ttsmi
        stderr = ""

    monkeypatch.setattr("os.path.isdir", lambda p: p == "/dev/tenstorrent")
    monkeypatch.setattr("os.listdir", lambda p: ["0", "3"] if p == "/dev/tenstorrent" else [])
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/tt-smi" if name == "tt-smi" else None)
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: FakeProc())
    monkeypatch.setenv("MOATGATE_CARD_LINKS", "ring")

    inv = detect_inventory()
    assert len(inv.cards) == 2
    assert inv.cards[0].device_node == "/dev/tenstorrent/0"
    assert inv.cards[1].device_node == "/dev/tenstorrent/3"
    assert inv.linked(0, 1)
    assert "MOATGATE_CARD_LINKS=ring" in inv.source


def test_bug05_reconcile_preexisting_weights_without_redownload(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "prechat", {
        "schema": 1, "id": "prechat", "version": "1.0.0", "display_name": "PreChat",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["prechat"],
        "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "chat"]},
        "topologies": [{"name": "1card", "cards": 1}],
        "models": [{"repo": "Qwen/Preloaded-Model", "revision": "main", "licence": "Apache-2.0"}],
        "licence": {"spdx": "Apache-2.0"},
    })
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=1)
    # Pre-populate weights on disk BEFORE Moatgate starts (simulating 600 GB bind mount)
    pre_dir = s.models_dir / "Qwen" / "Preloaded-Model@main"
    pre_dir.mkdir(parents=True)
    (pre_dir / "model.safetensors").write_bytes(b"real-weights-data")
    (pre_dir / "LICENSE").write_text("Apache-2.0", encoding="utf-8")

    with TestClient(create_app(s)) as c:
        hdr = _admin_headers(c)
        # 1. Reconciled automatically on startup / GET /api/models as state=downloaded, licence_accepted=None
        m = c.get("/api/models", headers=hdr).json()
        w = next(x for x in m["weights"] if x["repo"] == "Qwen/Preloaded-Model")
        assert w["state"] == "downloaded"
        assert w["on_disk"] is True
        assert w["licence_accepted"] is None
        # Plan validation still requires licence acceptance
        v0 = c.post("/api/plans/validate", json={"assignments": [
            {"plugin": "prechat", "topology": "1card", "cards": [0]}
        ]}, headers=hdr).json()
        assert not v0["ok"]
        assert any("licence not accepted" in e for e in v0["errors"])

        # 2. Accepting licence without re-downloading immediately enables the model!
        r_no = c.post("/api/downloads", json={"repo": "Qwen/Preloaded-Model", "revision": "main", "accept_licence": False},
                      headers=hdr)
        assert r_no.status_code == 400
        r_ok = c.post("/api/downloads", json={"repo": "Qwen/Preloaded-Model", "revision": "main", "accept_licence": True},
                      headers=hdr)
        assert r_ok.status_code == 202
        body = r_ok.json()
        assert body["state"] == "downloaded"
        assert body["licence_accepted"] is not None
        # Zero download tasks spawned!
        assert not c.app.state.core.downloads._tasks

        # 3. Plan validation now passes immediately
        v1 = c.post("/api/plans/validate", json={"assignments": [
            {"plugin": "prechat", "topology": "1card", "cards": [0]}
        ]}, headers=hdr).json()
        assert v1["ok"], v1


def test_bug10_fabric_sync_open_failure_and_accurate_rollback_msg(client, admin):
    # Default Runtime.open_failure includes wait_for_fabric_router_sync
    rt = Runtime(entry=["echo"])
    assert any("wait_for_fabric_router_sync" in p for p in rt.open_failure)

    download_all(client, admin)
    s = apply(client, admin, [TTS1])
    assert s["state"] == "done"

    # Case 1: Non-open failure (no reset/retry occurred) -> rollback msg must NOT claim "after a reset and one retry"
    ctl = client.app.state.core.controller
    sw = client.portal.call(ctl.apply, Plan(assignments=[CHAT1]), "admin",
                            {"fake-chat:1card:0": {"MOATGATE_FAKE_FAIL_LOAD": "boom"}})
    s_no_retry = wait_switch(client, admin, sw.id)
    assert s_no_retry["state"] == "rolled_back"
    assert "after a reset and one retry" not in (s_no_retry["error"] or "")
    assert "no reset/retry" in (s_no_retry["error"] or "")

    # Case 2: Fabric router sync failure -> matched by BUILTIN_OPEN_FAILURE_PATTERNS -> resets & retries -> succeeds!
    sw_fab = client.portal.call(ctl.apply, Plan(assignments=[CHAT1]), "admin",
                                {"fake-chat:1card:0": {"MOATGATE_FAKE_FAIL_FABRIC": "1"}})
    s_fab = wait_switch(client, admin, sw_fab.id)
    assert s_fab["state"] == "done", s_fab["log"]
    assert any("known device-open failure" in line for line in s_fab["log"])
    assert any("attempt 2" in line for line in s_fab["log"])

    # Case 3: Open failure that DID reset & retry and failed twice -> accurately states "after a reset and one retry"
    sw2 = client.portal.call(ctl.apply, Plan(assignments=[TTS1]), "admin",
                             {"fake-tts:card:1": {"MOATGATE_FAKE_FAIL_OPEN": "5"}})
    s_retried = wait_switch(client, admin, sw2.id)
    assert s_retried["state"] == "rolled_back"
    assert "after a reset and one retry" in (s_retried["error"] or "")


def test_bug11_cli_job_adapter_terminates_on_shutdown(tmp_path):
    sleep_py = tmp_path / "slow_job.py"
    sleep_py.write_text(
        "import time\n"
        "print('MOATGATE_PROGRESS 1/4 working', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    r = Runner("test-cli-shutdown")
    cb = CliJobAdapter(r, modality="video", cmd_env_var="MOATGATE_TEST_SLOW_CMD",
                       script_candidates=[sleep_py], default_out_ext="mp4", default_mime="video/mp4")
    cb.load(r)
    r.set_ready()

    async def _run():
        t0 = time.monotonic()
        task = asyncio.create_task(cb.execute_job({"prompt": "slow"}, job_id="vid_shut"))
        await asyncio.sleep(0.4)
        assert "vid_shut" in cb._active_procs
        # Simulate POST /shutdown firing shutdown hooks immediately
        r._shutting_down = True
        for fn in r._shutdown_hooks:
            fn()
        try:
            await asyncio.wait_for(task, timeout=8.0)
        except (asyncio.CancelledError, RuntimeError):
            pass
        elapsed = time.monotonic() - t0
        assert elapsed < 7.0, f"CliJobAdapter took too long to terminate: {elapsed:.1f}s"
        assert "vid_shut" not in cb._active_procs

    asyncio.run(_run())


def test_bug12_drama3_ack_lifts_428_with_minimax_installed(tmp_path):
    # MiniMax disclaimer about weights not being hosted must NOT be classified as hosted_service='notice'
    mm_lic = Licence(
        spdx="LicenseRef-MiniMax-H3-Community",
        osi=False,
        restrictions=[
            "Moatgate provides ONLY the local runner and quantization tooling — zero weights (original or quantized) are hosted or redistributed",
        ],
    )
    assert mm_lic.hosted_service == "review"
    d3_lic = Licence(
        spdx="LicenseRef-Fish-Audio",
        restrictions=["No hosted TTS service for others without a separate licence from Fish Audio"],
    )
    assert d3_lic.hosted_service == "notice"

    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "drama3", {
        "schema": 1, "id": "drama3", "version": "1.0.0", "display_name": "Drama 3",
        "modality": "tts", "api": ["POST /v1/audio/speech"], "model_names": ["drama3"],
        "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "tts"]},
        "topologies": [{"name": "card", "cards": 1}],
        "licence": {
            "spdx": "LicenseRef-Fish-Audio",
            "restrictions": ["No hosted TTS service for others without a separate licence from Fish Audio"],
        },
    })
    _write_plugin(pdir, "minimax-h3", {
        "schema": 1, "id": "minimax-h3", "version": "1.0.0", "display_name": "MiniMax H3",
        "modality": "video", "api": ["POST /v1/videos"], "model_names": ["minimax-h3"],
        "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "video"]},
        "topologies": [{"name": "1card", "cards": 1}],
        "licence": {
            "spdx": "LicenseRef-MiniMax-H3-Community",
            "osi": False,
            "restrictions": [
                "Moatgate provides ONLY the local runner and quantization tooling — zero weights (original or quantized) are hosted or redistributed",
            ],
        },
    })
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=1)
    with TestClient(create_app(s)) as c:
        hdr = _admin_headers(c)
        # Before ack -> 428 for drama3 only
        u428 = c.post("/api/users", json={"username": "alice", "password": "password123", "role": "operator"}, headers=hdr)
        assert u428.status_code == 428
        assert u428.json()["plugins"] == ["drama3"]

        # After acknowledging drama3 -> POST /api/users succeeds (201) even with minimax-h3 installed!
        ack = c.post("/api/licences/drama3/acknowledge",
                     json={"only_me": False, "operator_terms_accepted": True}, headers=hdr)
        assert ack.status_code == 200
        u201 = c.post("/api/users", json={"username": "alice", "password": "password123", "role": "operator"}, headers=hdr)
        assert u201.status_code == 201


def test_bug13_models_disk_and_host_health(client, admin):
    m = client.get("/api/models", headers=admin).json()
    assert "path" in m["disk"]
    assert Path(m["disk"]["path"]).resolve() == client.app.state.core.settings.models_dir.resolve()
    hh = client.get("/api/host/health", headers=admin).json()
    assert "models_disk" in hh
    assert hh["models_disk"]["total_gb"] > 0
