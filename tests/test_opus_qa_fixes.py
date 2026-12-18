"""Regression tests for Tier-3 Claude Opus QA findings (O-01 through O-09)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from moatgate import auth as auth_mod
from moatgate.app import create_app
from moatgate.minisign import generate_test_keypair, load_public_key, sign
from moatgate.store.index import IndexClient, IndexSource
from moatgate.totp import totp_code, verify_totp

from conftest import ADMIN_PW, make_settings
from helpers import CHAT1, IMG1, apply, download_all


ROOT = Path(__file__).resolve().parents[1]
HELPER_SCRIPT = ROOT / "deploy" / "helper" / "moatgate-helper.sh"
SEEDVR2_ADAPTER = ROOT.parent / "moatgate-plugin-seedvr2-7b" / "adapter" / "run_upscale.py"


def _write_plugin(base: Path, pid: str, manifest: dict) -> Path:
    d = base / pid
    d.mkdir(parents=True, exist_ok=True)
    (d / "moatgate.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return d


def _admin_headers(client: TestClient) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"password": ADMIN_PW})
    assert r.status_code == 200, r.text
    return {"x-moatgate-csrf": "1"}


def _admin_key(client: TestClient) -> tuple[str, dict[str, str]]:
    hdr = _admin_headers(client)
    k = client.post("/api/keys", json={"name": "adm", "scopes": {"admin": True}}, headers=hdr).json()["key"]
    client.cookies.clear()
    return k, {"Authorization": f"Bearer {k}"}


def _find_bash() -> str | None:
    if os.name == "nt":
        for cand in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
            if Path(cand).is_file():
                return cand
        for p in os.environ.get("PATH", "").split(os.pathsep):
            b = Path(p) / "bash.exe"
            if b.is_file() and "system32" not in str(b).lower() and "windowsapps" not in str(b).lower():
                return str(b)
        return None
    return shutil.which("bash")


# ---- O-01: Arbitrary file read via job body (seedvr2-7b + openai_api.py) ----
def test_o01_seedvr2_adapter_rejects_input_path_and_gateway_strips_path_keys(tmp_path):
    # 1. Direct test of seedvr2-7b/adapter/run_upscale.py if sibling repo is present
    if SEEDVR2_ADAPTER.is_file():
        model_dir = tmp_path / "model"
        model_dir.mkdir()
        vsr_root = tmp_path / "vsr"
        vsr_root.mkdir()
        seen_input = tmp_path / "seen_input.txt"
        (vsr_root / "upscale.py").write_text(
            "import argparse, pathlib\n"
            "ap = argparse.ArgumentParser()\n"
            "ap.add_argument('--input', required=True)\n"
            "ap.add_argument('--output', required=True)\n"
            "a = ap.parse_args()\n"
            f"pathlib.Path({str(seen_input)!r}).write_text(a.input, encoding='utf-8')\n"
            "pathlib.Path(a.output).write_bytes(pathlib.Path(a.input).read_bytes())\n",
            encoding="utf-8",
        )
        secret_vid = tmp_path / "other_user_private.mp4"
        secret_vid.write_bytes(b"SECRET_VIDEO_BYTES")
        out_mp4 = tmp_path / "out.mp4"
        req_file = tmp_path / "req.json"
        env = {
            **os.environ,
            "MOATGATE_MODEL_PATHS": str(model_dir),
            "SEEDVR2_ROOT": str(vsr_root),
            "MOATGATE_CARDS": "0",
        }

        # Attack payload with only input_path must fail with rc=2 and never invoke harness
        req_file.write_text(json.dumps({"task": "upscale", "input_path": str(secret_vid)}), encoding="utf-8")
        p1 = subprocess.run(
            [sys.executable, str(SEEDVR2_ADAPTER), "--request", str(req_file), "--output", str(out_mp4)],
            capture_output=True, text=True, env=env, timeout=30,
        )
        assert p1.returncode == 2
        assert not seen_input.exists()
        assert not out_mp4.exists()

        # Payload with both input_path and base64 input_video must ignore input_path and use isolated temp file
        good_bytes = b"SAFE_BASE64_MP4"
        req_file.write_text(
            json.dumps({
                "task": "upscale",
                "input_path": str(secret_vid),
                "input_video": base64.b64encode(good_bytes).decode("ascii"),
            }),
            encoding="utf-8",
        )
        p2 = subprocess.run(
            [sys.executable, str(SEEDVR2_ADAPTER), "--request", str(req_file), "--output", str(out_mp4)],
            capture_output=True, text=True, env=env, timeout=30,
        )
        assert p2.returncode == 0, p2.stderr
        passed_in = seen_input.read_text(encoding="utf-8")
        assert passed_in != str(secret_vid)
        assert "mg_vsr_" in passed_in
        assert out_mp4.read_bytes() == good_bytes

    # 2. Gateway defense-in-depth: strip client-supplied _* and *_path keys on video & music jobs
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "vid-demo", {
        "schema": 1, "id": "vid-demo", "version": "1.0.0", "display_name": "Vid Demo",
        "modality": "video", "api": ["POST /v1/videos"], "model_names": ["vid-demo"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "video"]},
        "topologies": [{"name": "c1", "cards": 1}], "licence": {"spdx": "Apache-2.0"},
    })
    _write_plugin(pdir, "mus-demo", {
        "schema": 1, "id": "mus-demo", "version": "1.0.0", "display_name": "Mus Demo",
        "modality": "music", "api": ["POST /v1/audio/music"], "model_names": ["mus-demo"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "music"]},
        "topologies": [{"name": "c1", "cards": 1}], "licence": {"spdx": "Apache-2.0"},
    })
    s = make_settings(tmp_path / "app", dev_plugin_dirs=[pdir], fake_cards=2)
    with TestClient(create_app(s)) as c:
        _, adm = _admin_key(c)
        download_all(c, adm)
        sw = apply(c, adm, [
            {"plugin": "vid-demo", "topology": "c1", "cards": [0]},
            {"plugin": "mus-demo", "topology": "c1", "cards": [1]},
        ])
        assert sw["state"] == "done"

        rv = c.post(
            "/v1/videos",
            json={
                "model": "vid-demo",
                "prompt": "clean prompt",
                "input_path": "/data/outputs/video/other.mp4",
                "OUTPUT_PATH": "/tmp/evil",
                "_job_id": "forged",
                "_internal": True,
                "extra": {"ref_path": "/etc/passwd", "keep": "yes"},
            },
            headers=adm,
        )
        assert rv.status_code == 202, rv.text
        vreq = rv.json()["request"]
        assert "input_path" not in vreq
        assert "OUTPUT_PATH" not in vreq
        assert "_job_id" not in vreq
        assert "_internal" not in vreq
        assert "ref_path" not in vreq["extra"]
        assert vreq["extra"]["keep"] == "yes"

        rm = c.post(
            "/v1/audio/music",
            json={
                "model": "mus-demo",
                "caption": "ambient synth",
                "audio_path": "/etc/passwd",
                "_bypass": 1,
            },
            headers=adm,
        )
        assert rm.status_code == 202, rm.text
        mreq = rm.json()["request"]
        assert "audio_path" not in mreq
        assert "_bypass" not in mreq


# ---- O-02: Hosted-service licence gate & allowed_for enforced per request ----
def test_o02_hosted_service_notice_and_allowed_for_enforced_per_request(tmp_path):
    pdir = tmp_path / "plugins"
    s = make_settings(tmp_path / "data", dev_plugin_dirs=[pdir], fake_cards=2)
    pdir.mkdir(parents=True, exist_ok=True)

    # Create a non-admin key BEFORE the notice-restricted plugin is installed
    with TestClient(create_app(s)) as c:
        _, adm = _admin_key(c)
        guest_key = c.post("/api/keys", json={"name": "guest", "scopes": {"admin": False}}, headers=adm).json()["key"]
        guest = {"Authorization": f"Bearer {guest_key}"}

    # Now install drama3 (hosted_service == "notice") and open chat plugin
    _write_plugin(pdir, "drama3", {
        "schema": 1, "id": "drama3", "version": "1.0.0", "display_name": "Drama 3",
        "modality": "tts", "api": ["POST /v1/audio/speech"], "model_names": ["drama3"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "tts"]},
        "topologies": [{"name": "c1", "cards": 1}],
        "licence": {
            "spdx": "LicenseRef-Fish-Audio",
            "restrictions": ["No hosted TTS service for others without a separate licence"],
        },
    })
    _write_plugin(pdir, "openchat", {
        "schema": 1, "id": "openchat", "version": "1.0.0", "display_name": "Open Chat",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["openchat"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "chat"]},
        "topologies": [{"name": "c1", "cards": 1}],
        "licence": {"spdx": "Apache-2.0", "osi": True},
    })

    with TestClient(create_app(s)) as c:
        _, adm = _admin_key(c)
        download_all(c, adm)
        sw = apply(c, adm, [
            {"plugin": "drama3", "topology": "c1", "cards": [0]},
            {"plugin": "openchat", "topology": "c1", "cards": [1]},
        ])
        assert sw["state"] == "done"

        # Non-admin must get 428 on drama3 (even though key was created earlier!)
        r_guest = c.post("/openai/v1/audio/speech", json={"model": "drama3", "input": "hello"}, headers=guest)
        assert r_guest.status_code == 428, r_guest.text
        assert "hosted-service" in r_guest.json()["error"]["message"].lower()

        # drama3 is hidden from non-admin /v1/models
        guest_models = [m["id"] for m in c.get("/v1/models", headers=guest).json()["data"]]
        assert "drama3" not in guest_models
        assert "openchat" in guest_models

        # Admin is still allowed on drama3
        assert c.post("/openai/v1/audio/speech", json={"model": "drama3", "input": "hello"}, headers=adm).status_code == 200

        # only_me=True even with operator_terms_accepted=True still refuses non-admin with 428
        c.post("/api/licences/drama3/acknowledge",
               json={"only_me": True, "operator_terms_accepted": True}, headers=adm)
        assert c.post("/v1/audio/speech", json={"model": "drama3", "input": "hello"}, headers=guest).status_code == 428

        # Accepting operator terms with only_me=False unlocks non-admin access
        ack = c.post("/api/licences/drama3/acknowledge",
                     json={"only_me": False, "operator_terms_accepted": True}, headers=adm)
        assert ack.status_code == 200
        assert c.post("/openai/v1/audio/speech", json={"model": "drama3", "input": "hello"}, headers=guest).status_code == 200

        # model_settings.allowed_for == "local" blocks non-admin with 403 while allowing admin
        assert c.put("/api/models/openchat/settings", json={"allowed_for": "local"}, headers=adm).status_code == 200
        r_loc = c.post("/v1/chat/completions", json={"model": "openchat", "messages": [{"role": "user", "content": "hi"}]},
                       headers=guest)
        assert r_loc.status_code == 403, r_loc.text
        assert c.post("/v1/chat/completions", json={"model": "openchat", "messages": [{"role": "user", "content": "hi"}]},
                      headers=adm).status_code == 200

        # Changing allowed_for to organisation re-allows non-admin
        assert c.put("/api/models/openchat/settings", json={"allowed_for": "organisation"}, headers=adm).status_code == 200
        assert c.post("/v1/chat/completions", json={"model": "openchat", "messages": [{"role": "user", "content": "hi"}]},
                      headers=guest).status_code == 200


# ---- O-03: Path traversal -> rmtree in Downloads.delete() ----
def test_o03_downloads_delete_blocks_traversal_and_undeclared(client, admin):
    s = client.app.state.settings
    victim = s.data_dir / "victim"
    victim.mkdir(parents=True, exist_ok=True)
    secret = victim / "keep.txt"
    secret.write_text("do-not-delete", encoding="utf-8")

    # Traversal attempt must fail and leave victim intact
    r1 = client.post("/api/downloads/delete", json={"repo": "a", "revision": "b/../../../victim"}, headers=admin)
    assert r1.status_code in (400, 404), r1.text
    assert secret.is_file() and secret.read_text(encoding="utf-8") == "do-not-delete"

    # Undeclared repo must return 404 even if directory exists under models_dir
    rogue = s.models_dir / "rogue-org" / "rogue-model@main"
    rogue.mkdir(parents=True, exist_ok=True)
    (rogue / "w.bin").write_bytes(b"123")
    r2 = client.post("/api/downloads/delete", json={"repo": "rogue-org/rogue-model", "revision": "main"}, headers=admin)
    assert r2.status_code == 404, r2.text
    assert (rogue / "w.bin").is_file()

    # Declared model in use must return 409; after stopping plan, delete succeeds cleanly
    download_all(client, admin)
    sw = apply(client, admin, [CHAT1])
    assert sw["state"] == "done"
    chat_w = client.app.state.core.registry.get("fake-chat").manifest.models[0]
    r_busy = client.post("/api/downloads/delete", json={"repo": chat_w.repo, "revision": chat_w.revision}, headers=admin)
    assert r_busy.status_code == 409, r_busy.text

    apply(client, admin, [])
    r_ok = client.post("/api/downloads/delete", json={"repo": chat_w.repo, "revision": chat_w.revision}, headers=admin)
    assert r_ok.status_code == 200, r_ok.text
    assert not client.app.state.core.downloads.path(chat_w.repo, chat_w.revision).exists()


# ---- O-04: Failed quantize is never silently erased or flipped to downloaded ----
def test_o04_failed_quantize_not_erased_and_weights_ready_requires_quantize(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "quant-fail", {
        "schema": 1, "id": "quant-fail", "version": "1.0.0", "display_name": "Quant Fail",
        "modality": "image", "api": ["POST /v1/images/generations"], "model_names": ["qfail-1"], "fake": True,
        "runtime": {"tt_metal": "none", "entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "image"]},
        "topologies": [{"name": "c1", "cards": 1}],
        "models": [{
            "repo": "example-org/Quant-Fail-Model",
            "revision": "main",
            "local_name": "qfail",
            "licence": "Apache-2.0",
            "quantize": {
                "entry": ["python", "-c", "import sys; sys.exit(1)"],
                "label": "Local BF4 quant",
                "format": "bf4",
                "cache_subdir": "quant_cache",
            },
        }],
        "licence": {"spdx": "Apache-2.0", "osi": True},
    })
    s = make_settings(tmp_path / "data", dev_plugin_dirs=[pdir], fake_cards=1)
    with TestClient(create_app(s)) as c:
        _, adm = _admin_key(c)
        dl = c.app.state.core.downloads
        repo, rev = "example-org/Quant-Fail-Model", "main"

        # 1. Pre-existing raw HF weights WITHOUT quantize marker must NOT reconcile to downloaded
        raw_dir = dl.path(repo, rev)
        raw_dir.mkdir(parents=True, exist_ok=True)
        (raw_dir / "model.safetensors").write_bytes(b"raw")
        assert dl.reconcile() == 0
        st0 = dl.state(repo, rev)
        assert st0["state"] == "not_downloaded"
        assert st0["quantized"] is False

        # 2. Failed quantize DB row must STAY failed with its error on /api/models poll & weights_ready
        c.app.state.db.execute(
            "INSERT INTO licence_acceptances(repo,revision,licence,principal,ts) VALUES(?,?,?,?,?)",
            (repo, rev, "Apache-2.0", "admin", time.time()),
        )
        dl._set(repo, rev, "failed", 0.0, "quantize failed: RuntimeError: OOM")
        models_resp = c.get("/api/models", headers=adm).json()
        w = next(x for x in models_resp["weights"] if x["repo"] == repo)
        assert w["state"] == "failed"
        assert "OOM" in (w["error"] or "")

        ok, reason = dl.weights_ready("quant-fail", "c1")
        assert not ok and "failed" in reason
        val = c.post("/api/plans/validate", json={"assignments": [{"plugin": "quant-fail", "topology": "c1", "cards": [0]}]},
                     headers=adm).json()
        assert not val["ok"]

        # 3. Retrying /api/downloads/quantize on raw weights on disk succeeds and unlocks weights_ready
        rq = c.post("/api/downloads/quantize", json={"repo": repo, "revision": rev}, headers=adm)
        assert rq.status_code == 202, rq.text
        t0 = time.time()
        while time.time() - t0 < 10.0:
            st = dl.state(repo, rev)
            if st["state"] == "downloaded":
                break
            time.sleep(0.05)
        assert dl.state(repo, rev)["state"] == "downloaded"
        ok2, _ = dl.weights_ready("quant-fail", "c1")
        assert ok2 is True

        # 4. If quantize marker disappears later, weights_ready refuses to load unquantized weights
        (s.cache_dir / "quant-fail" / "quant_cache" / "QUANTIZED.txt").unlink()
        ok3, reason3 = dl.weights_ready("quant-fail", "c1")
        assert not ok3 and "quantize incomplete" in reason3


# ---- O-05: Same-day index rollback & missing timestamp refused (IndexClient + helper) ----
def test_o05_index_same_day_rollback_and_missing_timestamp_refused(tmp_path):
    pub_s, sec_s = generate_test_keypair()
    pub = load_public_key(pub_s)

    def write_idx(d: Path, tc: str, plugins: list[dict]) -> bytes:
        d.mkdir(parents=True, exist_ok=True)
        raw = json.dumps({"schema": 1, "plugins": plugins, "boards": {}, "releases": []}).encode("utf-8")
        (d / "index.json").write_bytes(raw)
        (d / "index.json.minisig").write_text(sign(raw, sec_s, tc), encoding="utf-8")
        return raw

    no_ts = tmp_path / "no_ts"
    write_idx(no_ts, "moatgate-index file:index.json", [{"id": "notimestamp"}])
    c_no = IndexClient(tmp_path / "cache0", [IndexSource("official", str(no_ts), [pub], True)])
    st_no = c_no.refresh()["official"]
    assert st_no.error and "missing timestamp" in st_no.error.lower()
    assert c_no.entries() == []

    # Same-day ISO timestamps
    t_early = tmp_path / "t_early"
    t_late = tmp_path / "t_late"
    t_same_diff = tmp_path / "t_same_diff"
    t_newer = tmp_path / "t_newer"
    write_idx(t_early, "moatgate-index 2026-12-18T10:00:00Z file:index.json", [{"id": "early"}])
    write_idx(t_late, "moatgate-index 2026-12-18T14:00:00Z file:index.json", [{"id": "late"}])
    write_idx(t_same_diff, "moatgate-index 2026-12-18T14:00:00Z file:index.json", [{"id": "tampered-same-ts"}])
    write_idx(t_newer, "moatgate-index 2026-12-18T16:30:00Z file:index.json", [{"id": "newer"}])

    c = IndexClient(tmp_path / "cache1", [IndexSource("official", str(t_late), [pub], True)])
    assert c.refresh()["official"].error is None
    assert [e["id"] for e in c.entries()] == ["late"]

    # Identical bytes & same timestamp: allowed
    assert c.refresh()["official"].error is None

    # Earlier timestamp on the SAME day: refused!
    c.sources[0].url = str(t_early)
    st_rb = c.refresh()["official"]
    assert st_rb.error and "rollback" in st_rb.error.lower()
    assert [e["id"] for e in c.entries()] == ["late"]

    # Equal timestamp with DIFFERENT bytes: refused!
    c.sources[0].url = str(t_same_diff)
    st_eq = c.refresh()["official"]
    assert st_eq.error and "rollback" in st_eq.error.lower()
    assert [e["id"] for e in c.entries()] == ["late"]

    # Newer same-day timestamp: accepted!
    c.sources[0].url = str(t_newer)
    assert c.refresh()["official"].error is None
    assert [e["id"] for e in c.entries()] == ["newer"]

    # Legacy YYYY-MM-DD compatibility + upgrade to ISO timestamp
    leg_a = tmp_path / "leg_a"
    leg_b = tmp_path / "leg_b"
    write_idx(leg_a, "moatgate-index 2026-12-18 file:index.json", [{"id": "leg-a"}])
    write_idx(leg_b, "moatgate-index 2026-12-18 file:index.json", [{"id": "leg-b"}])
    c_leg = IndexClient(tmp_path / "cache2", [IndexSource("official", str(leg_a), [pub], True)])
    assert c_leg.refresh()["official"].error is None
    c_leg.sources[0].url = str(leg_b)
    assert "rollback" in (c_leg.refresh()["official"].error or "").lower()
    c_leg.sources[0].url = str(t_early)  # 2026-12-18T10:00:00Z > 2026-12-18T00:00:00Z
    assert c_leg.refresh()["official"].error is None
    assert [e["id"] for e in c_leg.entries()] == ["early"]


@pytest.mark.skipif(not _find_bash(), reason="bash not available")
def test_o05_helper_script_refuses_same_day_rollback(tmp_path):
    bash = _find_bash()
    assert bash is not None
    pub_s, sec_s = generate_test_keypair()
    pub_file = tmp_path / "index.pub"
    pub_file.write_text(pub_s, encoding="utf-8")

    # Provide a pure-Python minisign CLI shim that delegates to moatgate.minisign.verify
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    py_exe = sys.executable.replace("\\", "/")
    src_path = (ROOT / "src").as_posix()
    shim = bin_dir / "minisign"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f'PYTHONPATH="{src_path}" "{py_exe}" - "$@" <<\'PYEOF\'\n'
        "import sys\n"
        "from pathlib import Path\n"
        "from moatgate.minisign import load_public_key, verify\n"
        "args = sys.argv[1:]\n"
        "p = args[args.index('-p') + 1]\n"
        "m = args[args.index('-m') + 1]\n"
        "x = args[args.index('-x') + 1]\n"
        "verify(Path(m).read_bytes(), Path(x).read_text(encoding='utf-8'), [load_public_key(Path(p).read_text(encoding='utf-8'))])\n"
        "PYEOF\n",
        encoding="utf-8",
        newline="\n",
    )
    os.chmod(shim, 0o755)

    def mk_mirror(name: str, tc: str, version: str, digest: str) -> str:
        d = tmp_path / name
        d.mkdir(parents=True, exist_ok=True)
        raw = json.dumps({
            "schema": 1, "plugins": [], "boards": {},
            "releases": [{"version": version, "image_digest": digest, "yanked": False}],
        }).encode("utf-8")
        (d / "index.json").write_bytes(raw)
        (d / "index.json.minisig").write_text(sign(raw, sec_s, tc), encoding="utf-8")
        return d.resolve().as_uri()

    d_new = "sha256:" + "b" * 64
    d_old = "sha256:" + "a" * 64
    m_new = mk_mirror("m_new", "moatgate-index 2026-12-18T15:00:00Z file:index.json", "0.2.1", d_new)
    m_old = mk_mirror("m_old", "moatgate-index 2026-12-18T10:00:00Z file:index.json", "0.2.0", d_old)

    data = tmp_path / "data"
    (data / "control").mkdir(parents=True)
    (data / "db").mkdir()
    backup = data / "backups" / "20261218-000000"
    backup.mkdir(parents=True)
    sqlite3.connect(backup / "moatgate.sqlite").close()

    state_dir = tmp_path / "helper-state"
    state_dir.mkdir()
    env = {
        **os.environ,
        "PATH": f"{bin_dir.as_posix()}:{os.environ.get('PATH', '')}",
        "MOATGATE_HELPER_STATE_DIR": state_dir.as_posix(),
    }

    def run_once(req_id: str, url: str, ver: str, dig: str) -> dict:
        req = {"id": req_id, "action": "update", "version": ver, "digest": dig, "backup": backup.as_posix()}
        (data / "control" / "update-request").write_text(json.dumps(req), encoding="utf-8")
        p = subprocess.run(
            [
                bash, HELPER_SCRIPT.as_posix(),
                "--engine", "fake",
                "--data", data.as_posix(),
                "--pubkey", pub_file.as_posix(),
                "--index-url", url,
                "--once",
            ],
            capture_output=True, text=True, env=env, timeout=60,
        )
        assert p.returncode == 0, p.stderr
        return json.loads((data / "control" / "update-result").read_text(encoding="utf-8"))

    # 1. Newer index succeeds and persists last-release-ts
    r1 = run_once("r1", m_new, "0.2.1", d_new)
    assert r1["status"] == "updated", r1
    assert (state_dir / "last-release-ts").is_file()

    # 2. Same-day older index is refused (rollback)
    r2 = run_once("r2", m_old, "0.2.0", d_old)
    assert r2["status"] == "refused", r2
    assert "rollback" in r2["detail"].lower()

    # 3. Identical bytes with same timestamp still accepted
    r3 = run_once("r3", m_new, "0.2.1", d_new)
    assert r3["status"] == "updated", r3


# ---- O-06: Non-ASCII Unicode digits in TOTP code return 401/400 (never 500) and count toward throttle ----
def test_o06_totp_unicode_digits_no_500_and_throttled(tmp_path, monkeypatch):
    monkeypatch.setenv("MOATGATE_LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("MOATGATE_LOGIN_WINDOW_S", "60")

    # Unit check: Arabic-Indic digits never raise TypeError
    sec = "JBSWY3DPEHPK3PXP"
    assert verify_totp(sec, "١٢٣٤٥٦") is None
    assert verify_totp(sec, "۱۲۳۴۵۶") is None

    s = make_settings(tmp_path)
    with TestClient(create_app(s)) as c:
        hdr = _admin_headers(c)
        setup = c.post("/api/auth/totp/setup", headers=hdr).json()

        # Enable with Unicode digits returns 400 (not 500)
        bad_en = c.post("/api/auth/totp/enable", json={"code": "١٢٣٤٥٦"}, headers=hdr)
        assert bad_en.status_code == 400, bad_en.text

        # Enable with valid ASCII code
        good_code = totp_code(setup["secret"])
        assert c.post("/api/auth/totp/enable", json={"code": good_code}, headers=hdr).status_code == 200
        c.cookies.clear()

        # Repeated login attempts with Unicode digits return 401 and trigger 429 throttle!
        statuses = [
            c.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PW, "totp_code": "١٢٣٤٥٦"}).status_code
            for _ in range(4)
        ]
        assert statuses[:3] == [401, 401, 401], statuses
        assert statuses[3] == 429, statuses


# ---- O-07: Playground.tsx prevents stale closure overwriting conversations ----
def test_o07_playground_prevents_stale_closure_conversation_overwrite():
    tsx = (ROOT / "web" / "src" / "pages" / "Playground.tsx").read_text(encoding="utf-8")
    assert "activeConvRef" in tsx
    assert "chatGenRef" in tsx
    assert "disabled={busy}" in tsx
    # Guard before writing messages / saving conversation
    assert "activeConvRef.current === targetConvId" in tsx


# ---- O-08: Viewer role blocked (403) on /v1/images/generations and /v1/images/edits ----
def test_o08_viewer_blocked_on_image_generations_and_edits(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "img-edit", {
        "schema": 1, "id": "img-edit", "version": "1.0.0", "display_name": "Img Edit",
        "modality": "image", "api": ["POST /v1/images/generations", "POST /v1/images/edits"],
        "model_names": ["img-edit"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "image"]},
        "topologies": [{"name": "c1", "cards": 1}], "licence": {"spdx": "Apache-2.0"},
    })
    s = make_settings(tmp_path / "data", dev_plugin_dirs=[pdir], fake_cards=1)
    with TestClient(create_app(s)) as c:
        _, adm = _admin_key(c)
        download_all(c, adm)
        sw = apply(c, adm, [{"plugin": "img-edit", "topology": "c1", "cards": [0]}])
        assert sw["state"] == "done"

        # Create viewer user and sign in
        assert c.post("/api/users", json={"username": "roviewer", "password": "password123", "role": "viewer"},
                      headers=adm).status_code == 201
        assert c.post("/api/auth/login", json={"username": "roviewer", "password": "password123"}).status_code == 200
        vh = {"x-moatgate-csrf": "1"}

        r_gen = c.post("/v1/images/generations", json={"model": "img-edit", "prompt": "blocked"}, headers=vh)
        assert r_gen.status_code == 403, r_gen.text

        r_edit_json = c.post("/v1/images/edits", json={"model": "img-edit", "prompt": "blocked"}, headers=vh)
        assert r_edit_json.status_code == 403, r_edit_json.text

        r_edit_mp = c.post(
            "/v1/images/edits",
            data={"model": "img-edit", "prompt": "blocked"},
            files={"image": ("in.png", b"\x89PNG\r\n\x1a\n", "image/png")},
            headers=vh,
        )
        assert r_edit_mp.status_code == 403, r_edit_mp.text

        # Ensure zero outputs were persisted
        assert c.get("/api/outputs", headers=adm).json()["data"] == []


# ---- O-09: scrypt runs off the event loop & unknown usernames execute dummy scrypt ----
def test_o09_login_scrypt_nonblocking_and_dummy_hash_for_unknown_user(tmp_path, monkeypatch):
    import httpx

    s = make_settings(tmp_path)
    app = create_app(s)

    # 1. Verify unknown username still runs verify_password against _DUMMY_PASSWORD_HASH
    seen_hashes: list[str] = []
    orig_verify = auth_mod.verify_password

    def spy_verify(pw: str, stored: str) -> bool:
        seen_hashes.append(stored)
        return orig_verify(pw, stored)

    monkeypatch.setattr(auth_mod, "verify_password", spy_verify)

    with TestClient(app) as c:
        res = c.app.state.auth.check_password("wrong-password", username="does-not-exist-user")
        assert res is None
        assert len(seen_hashes) == 1
        assert seen_hashes[0] == auth_mod._DUMMY_PASSWORD_HASH

    # 2. Verify async login does not block the asyncio event loop while scrypt runs
    def slow_verify(pw: str, stored: str) -> bool:
        time.sleep(0.20)
        return orig_verify(pw, stored)

    monkeypatch.setattr(auth_mod, "verify_password", slow_verify)

    async def _run_concurrent():
        ticks = 0

        async def _ticker():
            nonlocal ticks
            for _ in range(10):
                await asyncio.sleep(0.02)
                ticks += 1

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            t_task = asyncio.create_task(_ticker())
            resp = await ac.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PW})
            await t_task
            assert resp.status_code == 200
            return ticks

    with TestClient(app):
        ticks = asyncio.run(_run_concurrent())
    assert ticks >= 5, f"event loop was blocked during login scrypt (ticks={ticks})"


# ---- O2-01: Legacy model_settings allowed_for="local" migrated & explicit opt-in enforced ----
def test_o2_01_legacy_allowed_for_local_migrated_and_explicit_opt_in_enforced(tmp_path):
    from moatgate.db import DB

    # 1. Verify DB migration #5 strips legacy unedited allowed_for="local" while preserving explicit rows
    db_path = tmp_path / "upgrade.sqlite"
    db = DB(db_path)
    assert db.schema_version() == 5
    # Simulate an upgraded v4 DB by resetting user_version=4 and inserting pre-migration rows
    db.execute("PRAGMA user_version = 4")
    db.execute(
        "INSERT INTO model_settings(name, body) VALUES(?, ?)",
        ("legacy-model", json.dumps({"load_on_demand": False, "allowed_for": "local"})),
    )
    db.execute(
        "INSERT INTO model_settings(name, body) VALUES(?, ?)",
        ("explicit-local", json.dumps({"load_on_demand": False, "allowed_for": "local", "allowed_for_explicit": True})),
    )
    db.execute(
        "INSERT INTO model_settings(name, body) VALUES(?, ?)",
        ("org-model", json.dumps({"load_on_demand": True, "allowed_for": "organisation"})),
    )
    db.close()

    db2 = DB(db_path)
    assert db2.schema_version() == 5
    leg = json.loads(db2.one("SELECT body FROM model_settings WHERE name='legacy-model'")["body"])
    exp = json.loads(db2.one("SELECT body FROM model_settings WHERE name='explicit-local'")["body"])
    org = json.loads(db2.one("SELECT body FROM model_settings WHERE name='org-model'")["body"])
    assert "allowed_for" not in leg
    assert leg["load_on_demand"] is False
    assert exp["allowed_for"] == "local" and exp["allowed_for_explicit"] is True
    assert org["allowed_for"] == "organisation" and org["load_on_demand"] is True
    db2.close()

    # 2. End-to-end gateway check: legacy row does NOT lock out non-admin, explicit PUT DOES lock out non-admin
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "openchat", {
        "schema": 1, "id": "openchat", "version": "1.0.0", "display_name": "Open Chat",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["openchat"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "chat"]},
        "topologies": [{"name": "c1", "cards": 1}],
        "licence": {"spdx": "Apache-2.0", "osi": True},
    })
    s = make_settings(tmp_path / "app", dev_plugin_dirs=[pdir], fake_cards=1)
    with TestClient(create_app(s)) as c:
        _, adm = _admin_key(c)
        guest_key = c.post("/api/keys", json={"name": "guest", "scopes": {"admin": False}}, headers=adm).json()["key"]
        guest = {"Authorization": f"Bearer {guest_key}"}
        download_all(c, adm)
        sw = apply(c, adm, [{"plugin": "openchat", "topology": "c1", "cards": [0]}])
        assert sw["state"] == "done"

        # Even if a legacy row without allowed_for_explicit is inserted directly, non-admin stays allowed
        c.app.state.db.execute(
            "INSERT OR REPLACE INTO model_settings(name, body) VALUES(?, ?)",
            ("openchat", json.dumps({"load_on_demand": False, "allowed_for": "local"})),
        )
        r_ok = c.post("/v1/chat/completions", json={"model": "openchat", "messages": [{"role": "user", "content": "hi"}]},
                      headers=guest)
        assert r_ok.status_code == 200, r_ok.text
        assert "openchat" in [m["id"] for m in c.get("/v1/models", headers=guest).json()["data"]]

        # Toggling load_on_demand without sending allowed_for cleans legacy row and keeps non-admin allowed
        r_tog = c.put("/api/models/openchat/settings", json={"load_on_demand": True}, headers=adm)
        assert r_tog.status_code == 200, r_tog.text
        assert "allowed_for" not in r_tog.json()
        assert c.post("/v1/chat/completions", json={"model": "openchat", "messages": [{"role": "user", "content": "hi"}]},
                      headers=guest).status_code == 200

        # Explicit PUT {"allowed_for": "local"} DOES enforce admin-only (403 for non-admin, 200 for admin)
        r_exp = c.put("/api/models/openchat/settings", json={"allowed_for": "local"}, headers=adm)
        assert r_exp.status_code == 200, r_exp.text
        assert r_exp.json()["allowed_for"] == "local" and r_exp.json()["allowed_for_explicit"] is True
        assert c.post("/v1/chat/completions", json={"model": "openchat", "messages": [{"role": "user", "content": "hi"}]},
                      headers=guest).status_code == 403
        assert "openchat" not in [m["id"] for m in c.get("/v1/models", headers=guest).json()["data"]]
        assert c.post("/v1/chat/completions", json={"model": "openchat", "messages": [{"role": "user", "content": "hi"}]},
                      headers=adm).status_code == 200

        # Subsequent UI-style toggle (omitting allowed_for) preserves explicit admin-only restriction
        r_tog2 = c.put("/api/models/openchat/settings", json={"load_on_demand": False}, headers=adm)
        assert r_tog2.status_code == 200 and r_tog2.json().get("allowed_for") == "local"
        assert c.post("/v1/chat/completions", json={"model": "openchat", "messages": [{"role": "user", "content": "hi"}]},
                      headers=guest).status_code == 403

        # Explicitly clearing allowed_for=None restores non-admin access
        r_clr = c.put("/api/models/openchat/settings", json={"allowed_for": None}, headers=adm)
        assert r_clr.status_code == 200 and "allowed_for" not in r_clr.json()
        assert c.post("/v1/chat/completions", json={"model": "openchat", "messages": [{"role": "user", "content": "hi"}]},
                      headers=guest).status_code == 200

    # 3. Verify Models.tsx does not echo n.settings (including legacy allowed_for) on UI toggles
    models_tsx = (ROOT / "web" / "src" / "pages" / "Models.tsx").read_text(encoding="utf-8")
    assert "...n.settings" not in models_tsx


# ---- O2-02: DELETE /api/plugins/{pid}?weights=true deletes unshared weights & logs plugin.remove ----
def test_o2_02_plugin_remove_with_weights_succeeds_and_preserves_shared(tmp_path):
    pdir_dev = tmp_path / "dev_plugins"
    _write_plugin(pdir_dev, "shared-peer", {
        "schema": 1, "id": "shared-peer", "version": "1.0.0", "display_name": "Shared Peer",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["shared-peer"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "chat"]},
        "topologies": [{"name": "cpu", "cards": 0}],
        "models": [{"repo": "example-org/shared-weights", "revision": "main", "licence": "Apache-2.0"}],
        "licence": {"spdx": "Apache-2.0", "osi": True},
    })

    s = make_settings(tmp_path / "data", dev_plugin_dirs=[pdir_dev], fake_cards=1)
    # Install a store-managed plugin under plugins_dir declaring one unshared weight and one shared weight
    inst_dir = s.plugins_dir / "removable-plug" / "1.0.0"
    inst_dir.mkdir(parents=True, exist_ok=True)
    (inst_dir / "moatgate.yaml").write_text(yaml.safe_dump({
        "schema": 1, "id": "removable-plug", "version": "1.0.0", "display_name": "Removable Plug",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["removable-plug"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "chat"]},
        "topologies": [{"name": "cpu", "cards": 0}],
        "models": [
            {"repo": "example-org/only-removable", "revision": "main", "licence": "Apache-2.0"},
            {"repo": "example-org/shared-weights", "revision": "main", "licence": "Apache-2.0"},
        ],
        "licence": {"spdx": "Apache-2.0", "osi": True},
    }), encoding="utf-8")

    with TestClient(create_app(s)) as c:
        _, adm = _admin_key(c)
        c.app.state.db.execute(
            "INSERT INTO plugin_installs(id,version,source,trust,installed,approved_by) VALUES(?,?,?,?,?,?)",
            ("removable-plug", "1.0.0", "test", "community", time.time(), "admin"),
        )
        c.app.state.core.store.activate("removable-plug", "1.0.0")
        download_all(c, adm)
        dl = c.app.state.core.downloads
        unshared_path = dl.path("example-org/only-removable", "main")
        shared_path = dl.path("example-org/shared-weights", "main")
        assert unshared_path.is_dir() and shared_path.is_dir()

        # DELETE /api/plugins/removable-plug?weights=true must succeed (200), remove only unshared weights, and log event
        r_del = c.delete("/api/plugins/removable-plug?weights=true", headers=adm)
        assert r_del.status_code == 200, r_del.text
        body = r_del.json()
        assert body["code"] is True
        assert body["weights"] == ["example-org/only-removable"]
        assert not unshared_path.exists()
        assert shared_path.is_dir()

        # Verify plugin.remove event was recorded
        ev = c.app.state.db.one("SELECT kind, detail FROM events WHERE kind='plugin.remove' ORDER BY id DESC LIMIT 1")
        assert ev is not None
        detail = json.loads(ev["detail"])
        assert detail["id"] == "removable-plug"
        assert detail["weights"] == ["example-org/only-removable"]

        # O-03 external guard remains intact: external POST /api/downloads/delete on undeclared repo still returns 404
        rogue = s.models_dir / "rogue-org" / "undeclared@main"
        rogue.mkdir(parents=True, exist_ok=True)
        (rogue / "w.bin").write_bytes(b"keep")
        r_ext = c.post("/api/downloads/delete", json={"repo": "rogue-org/undeclared", "revision": "main"}, headers=adm)
        assert r_ext.status_code == 404, r_ext.text
        assert (rogue / "w.bin").is_file()


# ---- O2-03: Concurrent auth requests cannot bypass brute-force throttle ----
def test_o2_03_concurrent_auth_attempts_cannot_bypass_throttle(tmp_path, monkeypatch):
    import httpx

    orig_verify = auth_mod.verify_password

    def slow_verify(pw: str, stored: str) -> bool:
        time.sleep(0.05)
        return orig_verify(pw, stored)

    monkeypatch.setattr(auth_mod, "verify_password", slow_verify)

    # 1. 40 concurrent wrong-password logins with default limit (10): at most 10 get 401, rest immediately get 429
    s1 = make_settings(tmp_path / "login_conc")
    app1 = create_app(s1)

    async def _burst_login():
        transport = httpx.ASGITransport(app=app1)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            resps = await asyncio.gather(*[
                ac.post("/api/auth/login", json={"username": "admin", "password": f"wrong-{i}"})
                for i in range(40)
            ])
            return [r.status_code for r in resps]

    with TestClient(app1):
        codes = asyncio.run(_burst_login())
    assert codes.count(401) <= 10, f"throttle bypassed: {codes.count(401)} x 401, {codes.count(429)} x 429"
    assert codes.count(401) == 10 and codes.count(429) == 30, codes

    # 2. Successful logins release their single reservation from the shared IP bucket (no NAT self-DoS)
    monkeypatch.setattr(auth_mod, "verify_password", orig_verify)
    s_nat = make_settings(tmp_path / "nat_ok")
    with TestClient(create_app(s_nat), client=("10.50.0.1", 50000)) as c_nat:
        for _ in range(35):
            r_ok = c_nat.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PW})
            assert r_ok.status_code == 200, r_ok.text

    # 3. Concurrent change_password & totp/disable bursts also respect the throttle
    monkeypatch.setattr(auth_mod, "verify_password", slow_verify)
    monkeypatch.setenv("MOATGATE_LOGIN_MAX_ATTEMPTS", "5")
    s2 = make_settings(tmp_path / "pw_totp_conc")
    app2 = create_app(s2)

    async def _burst_pw_and_totp():
        transport = httpx.ASGITransport(app=app2)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            r_in = await ac.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PW})
            assert r_in.status_code == 200
            hdr = {"x-moatgate-csrf": "1"}

            # 20 concurrent wrong current_password attempts on /api/auth/password
            pw_resps = await asyncio.gather(*[
                ac.post(
                    "/api/auth/password",
                    json={"current_password": f"bad-{i}", "password": "new-password-1234"},
                    headers=hdr,
                )
                for i in range(20)
            ])
            pw_codes = [r.status_code for r in pw_resps]

            # Enable TOTP, then fire 20 concurrent wrong-password /api/auth/totp/disable attempts
            setup = (await ac.post("/api/auth/totp/setup", headers=hdr)).json()
            assert (await ac.post("/api/auth/totp/enable", json={"code": totp_code(setup["secret"])}, headers=hdr)).status_code == 200
            totp_resps = await asyncio.gather(*[
                ac.post(
                    "/api/auth/totp/disable",
                    json={"password": f"bad-{i}", "code": "000000"},
                    headers=hdr,
                )
                for i in range(20)
            ])
            totp_codes = [r.status_code for r in totp_resps]
            return pw_codes, totp_codes

    with TestClient(app2):
        pw_codes, totp_codes = asyncio.run(_burst_pw_and_totp())
    assert pw_codes.count(401) == 5 and pw_codes.count(429) == 15, pw_codes
    assert totp_codes.count(401) == 5 and totp_codes.count(429) == 15, totp_codes
