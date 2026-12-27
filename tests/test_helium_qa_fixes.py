"""Comprehensive regression tests for Helium QA findings H-01 through H-31."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from moatgate.app import create_app
from moatgate.control.inventory import _parse_ttsmi_snapshot, match_hwmon_to_cards
from moatgate.control.plans import Assignment, Plan, suggested_presets
from moatgate.control.supervisor import Instance
from moatgate.env_util import clean_subprocess_env
from moatgate.errors import APIError
from moatgate.gateway.anthropic_api import to_openai
from moatgate.gateway.openai_api import apply_sampling, cap_tokens
from moatgate.gateway.router import Target
from moatgate.log import RedactFilter, redact, setup_logging
from moatgate.minisign import generate_keypair
from moatgate.plugins.manifest import Manifest
from moatgate.plugins.registry import Plugin
from moatgate.store.fetch import FetchError, fetch_git, tree_hash_git
from moatgate.store.index import MAX_INDEX_BYTES, IndexClient, IndexSource, _read
from moatgate_runner.fakes import placeholder_png

from conftest import ADMIN_PW, make_settings
from helpers import apply, download_all

ROOT = Path(__file__).resolve().parents[1]


def _login(client: TestClient, username: str = "admin", password: str = ADMIN_PW) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"x-moatgate-csrf": "1"}


def _admin_key(client: TestClient, name: str = "qa-admin") -> tuple[str, dict[str, str]]:
    csrf = _login(client)
    r = client.post("/api/keys", json={"name": name, "scopes": {"admin": True}}, headers=csrf)
    assert r.status_code == 201, r.text
    client.cookies.clear()
    return r.json()["id"], {"Authorization": f"Bearer {r.json()['key']}"}


def _write_plugin(root: Path, pid: str, data: dict) -> Path:
    d = root / pid
    d.mkdir(parents=True, exist_ok=True)
    (d / "moatgate.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return d


def _sample_target(greedy: bool = True) -> Target:
    m = Manifest.model_validate({
        "schema": 1, "id": "t-chat", "version": "1.0.0", "display_name": "T Chat",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["t-chat"],
        "fake": True, "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes"]},
        "topologies": [{"name": "c1", "cards": 1, "context": 4096, "max_output_tokens": 512}],
        "licence": {"spdx": "Apache-2.0"},
        "sampling": {"temperature": [0, 0] if greedy else [0, 2]},
    })
    pl = Plugin(m, Path("."), "local", "dev")
    inst = Instance(plugin=pl, topology=m.topologies[0], cards=[0])
    return Target("t-chat", pl, inst)


# ---- H-01 & H-18: Shell scripts hardening & syntax ----
def test_h01_h18_shell_scripts_hardened_and_lf():
    helper = (ROOT / "deploy" / "helper" / "moatgate-helper.sh").read_bytes()
    install = (ROOT / "deploy" / "install.sh").read_bytes()
    dev_fake = (ROOT / "scripts" / "dev-fake.sh").read_bytes()

    for name, raw in (("moatgate-helper.sh", helper), ("install.sh", install), ("dev-fake.sh", dev_fake)):
        assert b"\r\n" not in raw, f"{name} must use LF line endings"

    h_text = helper.decode("utf-8")
    assert "realpath -e" in h_text
    assert '"$backups_root"/*' in h_text
    assert '[ -L "$backup" ]' in h_text
    assert "--no-dereference" in h_text
    assert "chown moatgate:moatgate" in h_text
    assert '{ podman healthcheck run systemd-"$UNIT" >/dev/null 2>&1 || true; }' in h_text

    i_text = install.decode("utf-8")
    assert 'if [ ${#devs[@]} -gt 0 ]; then' in i_text
    assert '[ "$GID" = 0 ] && [ "$MODE" != 666 ]' in i_text

    d_lines = dev_fake.decode("utf-8").splitlines()
    assert d_lines[2].startswith("# ")


# ---- H-02 & H-29: Extra index validation, corrupt cache, size cap ----
def test_h02_h29_index_validation_and_corrupt_cache(tmp_path):
    pub, _ = generate_keypair()
    s = make_settings(tmp_path)
    with TestClient(create_app(s)) as c:
        _, hdr = _admin_key(c)
        # Traversal name rejected
        r = c.post("/api/store/indexes", json={"name": "../../evil", "url": "https://example.com/idx", "pubkey": pub},
                   headers=hdr)
        assert r.status_code == 400
        # Reserved name "official" rejected
        r2 = c.post("/api/store/indexes", json={"name": "official", "url": "https://example.com/idx", "pubkey": pub},
                    headers=hdr)
        assert r2.status_code == 400
        # Non-HTTPS URL rejected
        r3 = c.post("/api/store/indexes", json={"name": "my-idx", "url": "http://example.com/idx", "pubkey": pub},
                    headers=hdr)
        assert r3.status_code == 400
        r4 = c.post("/api/store/indexes", json={"name": "my-idx", "url": "file:///etc", "pubkey": pub}, headers=hdr)
        assert r4.status_code == 400
        # Valid name + HTTPS accepted
        r5 = c.post("/api/store/indexes", json={"name": "my-idx", "url": "https://example.com/idx", "pubkey": pub},
                    headers=hdr)
        assert r5.status_code == 200

    # Corrupt cache JSON does not crash IndexClient.__init__
    cdir = tmp_path / "idx_cache"
    cdir.mkdir()
    (cdir / "official.json").write_text("{corrupt json", encoding="utf-8")
    ic = IndexClient(cdir, [IndexSource("official", str(tmp_path), [], True), IndexSource("../../bad", str(tmp_path), [], False)])
    assert "official" in ic.states
    assert "../../bad" not in ic.states

    # Size limit on local index file
    big_dir = tmp_path / "big_idx"
    big_dir.mkdir()
    (big_dir / "index.json").write_bytes(b"x" * (MAX_INDEX_BYTES + 10))
    with pytest.raises(ValueError, match="limit"):
        _read(str(big_dir), "index.json")


# ---- H-03: Voice upload path traversal via admin key name ----
def test_h03_voices_keyed_by_immutable_key_id(tmp_path):
    s = make_settings(tmp_path)
    with TestClient(create_app(s)) as c:
        kid, hdr = _admin_key(c, name="../escape")
        wav = b"RIFF" + b"\x00" * 64
        r = c.post(
            "/api/voices",
            data={"name": "testv", "transcript": "hello", "consent": "true"},
            files={"file": ("v.wav", wav, "audio/wav")},
            headers=hdr,
        )
        assert r.status_code == 201, r.text
        vid = r.json()["id"]
        assert not (s.data_dir / "escape").exists()
        expected = s.voices_dir / f"key-{kid}" / f"{vid}.wav"
        assert expected.is_file()
        assert c.delete(f"/api/voices/{vid}", headers=hdr).status_code == 200
        assert not expected.exists()


# ---- H-04: Hosted-service 428 guardrail on PATCH /api/keys and PATCH /api/users ----
def test_h04_hosted_service_guardrail_on_patch(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "restricted-tts", {
        "schema": 1, "id": "restricted-tts", "version": "1.0.0", "display_name": "Restricted TTS",
        "modality": "tts", "api": ["POST /v1/audio/speech"], "model_names": ["r-tts"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "tts"]},
        "topologies": [{"name": "c1", "cards": 1}],
        "licence": {"spdx": "LicenseRef-Custom", "restrictions": ["No hosted TTS service for others"]},
    })
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir])
    with TestClient(create_app(s)) as c:
        _, hdr = _admin_key(c)
        # Create admin key succeeds, patching scopes to non-admin must return 428
        rk = c.post("/api/keys", json={"name": "k1", "scopes": {"admin": True}}, headers=hdr)
        assert rk.status_code == 201
        kid = rk.json()["id"]
        rp = c.patch(f"/api/keys/{kid}", json={"scopes": {"admin": False}}, headers=hdr)
        assert rp.status_code == 428, rp.text

        # Create admin user succeeds, patching role to user must return 428
        ru = c.post("/api/users", json={"username": "bob", "password": "password123", "role": "admin"}, headers=hdr)
        assert ru.status_code == 201
        rpu = c.patch("/api/users/bob", json={"role": "user"}, headers=hdr)
        assert rpu.status_code == 428, rpu.text


# ---- H-05 & H-17: Ownership/RBAC on conversations, outputs, jobs, /outputs/*.meta.json, /api/state/me ----
def test_h05_h17_ownership_rbac_and_non_admin_state_me(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "gen-img", {
        "schema": 1, "id": "gen-img", "version": "1.0.0", "display_name": "Gen Img",
        "modality": "image", "api": ["POST /v1/images/generations"], "model_names": ["gen-img"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "image"]},
        "topologies": [{"name": "c1", "cards": 1}], "licence": {"spdx": "Apache-2.0"},
    })
    _write_plugin(pdir, "gen-vid", {
        "schema": 1, "id": "gen-vid", "version": "1.0.0", "display_name": "Gen Vid",
        "modality": "video", "api": ["POST /v1/videos"], "model_names": ["gen-vid"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "video"]},
        "topologies": [{"name": "c1", "cards": 1}], "licence": {"spdx": "Apache-2.0"},
    })
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=2)
    with TestClient(create_app(s)) as c:
        _, admin = _admin_key(c)
        download_all(c, admin)
        sw = apply(c, admin, [
            {"plugin": "gen-img", "topology": "c1", "cards": [0]},
            {"plugin": "gen-vid", "topology": "c1", "cards": [1]},
        ])
        assert sw["state"] == "done"

        # Create admin conversation, image output, and video job
        conv_id = c.post("/api/conversations", json={"title": "Secret", "messages": [{"role": "user", "content": "TOPSECRET"}]},
                         headers=admin).json()["id"]
        img_res = c.post("/v1/images/generations", json={"model": "gen-img", "prompt": "admin art"}, headers=admin)
        assert img_res.status_code == 200
        img_url = "/" + img_res.json()["data"][0]["url"].split("/", 3)[-1]
        img_out_id = img_res.json()["data"][0]["output_id"]

        vid_id = c.post("/v1/videos", json={"model": "gen-vid", "prompt": "admin vid"}, headers=admin).json()["id"]
        for _ in range(100):
            if c.get(f"/v1/videos/{vid_id}", headers=admin).json()["status"] == "completed":
                break
            time.sleep(0.05)

        # Sidecar .meta.json must be blocked even for admin on /outputs/{kind}/{name}
        assert c.get(img_url + ".meta.json", headers=admin).status_code == 404

        # Scoped non-admin key cannot read/delete admin's conversation, output, file, or video job
        rk = c.post("/api/keys", json={"name": "scoped", "scopes": {"admin": False, "models": ["nonexistent"]}},
                    headers=admin)
        scoped = {"Authorization": f"Bearer {rk.json()['key']}"}
        assert c.get("/api/conversations", headers=scoped).json()["data"] == []
        assert c.get(f"/api/conversations/{conv_id}", headers=scoped).status_code == 403
        assert c.delete(f"/api/conversations/{conv_id}", headers=scoped).status_code == 403
        assert c.get("/api/outputs", headers=scoped).json()["data"] == []
        assert c.patch(f"/api/outputs/{img_out_id}", json={"pinned": True}, headers=scoped).status_code == 403
        assert c.delete(f"/api/outputs/{img_out_id}", headers=scoped).status_code == 403
        assert c.get(img_url, headers=scoped).status_code == 403
        assert c.get("/v1/videos", headers=scoped).json()["data"] == []
        assert c.get(f"/v1/videos/{vid_id}", headers=scoped).status_code == 403
        assert c.delete(f"/v1/videos/{vid_id}", headers=scoped).status_code == 403

        # Viewer user: read-only, gets 403 on writes and 403 on /api/state, 200 on /api/state/me
        assert c.post("/api/users", json={"username": "v1", "password": "password123", "role": "viewer"},
                      headers=admin).status_code == 201
        v_csrf = _login(c, "v1", "password123")
        assert c.get("/api/state").status_code == 403
        st_me = c.get("/api/state/me")
        assert st_me.status_code == 200
        assert len(st_me.json()["instances"]) == 2
        assert c.post("/api/conversations", json={"title": "Nope"}, headers=v_csrf).status_code == 403
        assert c.post("/v1/videos", json={"model": "gen-vid", "prompt": "nope"}, headers=v_csrf).status_code == 403


# ---- H-06: Subprocess environment allowlist ----
def test_h06_subprocess_env_allowlist(monkeypatch, tmp_path):
    monkeypatch.setenv("MOATGATE_ADMIN_PASSWORD", "supersecretpw")
    monkeypatch.setenv("HF_TOKEN", "hf_supersecrettoken12345")
    monkeypatch.setenv("CUSTOM_API_KEY", "ak_secret")
    monkeypatch.setenv("MY_DB_PASSWORD", "db_secret")
    monkeypatch.setenv("JWT_SECRET", "jwt_secret")
    monkeypatch.setenv("TT_METAL_HOME", "/opt/tt-metal")

    env = clean_subprocess_env({"MOATGATE_FAKE": "1"})
    assert "MOATGATE_ADMIN_PASSWORD" not in env
    assert "HF_TOKEN" not in env
    assert "CUSTOM_API_KEY" not in env
    assert "MY_DB_PASSWORD" not in env
    assert "JWT_SECRET" not in env
    assert env.get("TT_METAL_HOME") == "/opt/tt-metal"
    assert env.get("MOATGATE_FAKE") == "1"


# ---- H-07, H-08, H-09, H-12 ----
def test_h07_telemetry_card_dram_gb_and_h12_studio_pack(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "p-chat", {
        "schema": 1, "id": "p-chat", "version": "1.0.0", "display_name": "P Chat",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["p-chat"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes"]},
        "topologies": [{"name": "c1", "cards": 1, "card_dram_gb": 22.5}], "licence": {"spdx": "Apache-2.0"},
    })
    _write_plugin(pdir, "p-tts", {
        "schema": 1, "id": "p-tts", "version": "1.0.0", "display_name": "P TTS",
        "modality": "tts", "api": ["POST /v1/audio/speech"], "model_names": ["p-tts"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "tts"]},
        "topologies": [{"name": "c1", "cards": 1, "card_dram_gb": "unmeasured"}], "licence": {"spdx": "Apache-2.0"},
    })
    _write_plugin(pdir, "p-stt", {
        "schema": 1, "id": "p-stt", "version": "1.0.0", "display_name": "P STT",
        "modality": "stt", "api": ["POST /v1/audio/transcriptions"], "model_names": ["p-stt"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "stt"]},
        "topologies": [{"name": "cpu", "cards": 0}], "licence": {"spdx": "Apache-2.0"},
    })
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=2)
    with TestClient(create_app(s)) as c:
        _, hdr = _admin_key(c)
        download_all(c, hdr)
        sw = apply(c, hdr, [
            {"plugin": "p-chat", "topology": "c1", "cards": [0]},
            {"plugin": "p-tts", "topology": "c1", "cards": [1]},
        ])
        assert sw["state"] == "done"

        # H-07: sample_once must succeed without AttributeError and record numeric card_dram_gb (and None for unmeasured)
        rows = c.app.state.core.telemetry.sample_once()
        by_card = {r["card"]: r for r in rows}
        assert by_card[0]["ddr_used_gb"] == 22.5
        assert by_card[1]["ddr_used_gb"] is None

        # H-12: Studio pack includes tts and stt
        presets = suggested_presets(c.app.state.core.registry, c.app.state.core.inventory())
        studio = next((p for p in presets if p["name"] == "Multi-Modality Studio Pack"), None)
        assert studio is not None
        pids = {a["plugin"] for a in studio["assignments"]}
        assert "p-tts" in pids and "p-stt" in pids

        # H-08: builder.py has no timeout_minutes reference
        builder_src = (ROOT / "src" / "moatgate" / "store" / "builder.py").read_text(encoding="utf-8")
        assert "timeout_minutes" not in builder_src


def test_h09_selftest_does_not_mutate_global_fake(tmp_path):
    pdir = tmp_path / "plugins"
    pl_path = _write_plugin(pdir, "p-st", {
        "schema": 1, "id": "p-st", "version": "1.0.0", "display_name": "P ST",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["p-st"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes"]},
        "topologies": [{"name": "c1", "cards": 1}], "licence": {"spdx": "Apache-2.0"},
    })
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake=False)
    app = create_app(s)
    core = app.state.core
    pl = core.registry.get("p-st")
    assert s.fake is False
    res = asyncio.run(core.store.selftest("p-st", "1.0.0", pl.manifest, pl_path))
    assert res["ok"] is True, res
    assert s.fake is False


# ---- H-13, H-14, H-15, H-28: Downloads .partial, Storage, Jobs cancel/prune ----
def test_h13_h14_h15_h28_downloads_storage_and_jobs(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "p-vid", {
        "schema": 1, "id": "p-vid", "version": "1.0.0", "display_name": "P Vid",
        "modality": "video", "api": ["POST /v1/videos"], "model_names": ["p-vid"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "video"]},
        "topologies": [{"name": "c1", "cards": 1}],
        "models": [{"repo": "org/vid-model", "revision": "main", "licence": "Apache-2.0"}],
        "licence": {"spdx": "Apache-2.0"},
    })
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=1)
    with TestClient(create_app(s)) as c:
        _, hdr = _admin_key(c)
        core = c.app.state.core

        # H-13: directory with .partial is NOT reconciled as downloaded
        wdir = s.models_dir / "org" / "vid-model@main"
        wdir.mkdir(parents=True)
        (wdir / "weights.bin").write_bytes(b"partial")
        (wdir / ".partial").write_text("in-progress\n")
        assert core.downloads.reconcile() == 0
        assert core.downloads.state("org/vid-model", "main")["state"] == "not_downloaded"
        (wdir / ".partial").unlink()
        assert core.downloads.reconcile() == 1
        assert core.downloads.state("org/vid-model", "main")["state"] == "downloaded"

        # Accept licence & start plugin
        download_all(c, hdr)
        sw = apply(c, hdr, [{"plugin": "p-vid", "topology": "c1", "cards": [0]}])
        assert sw["state"] == "done"

        # H-14: delete_weight rejects trailing slash and parent org dir while active; delete_cache rejects active plugin
        assert c.delete("/api/storage/weights/org/vid-model@main/", headers=hdr).status_code == 409
        assert c.delete("/api/storage/weights/org", headers=hdr).status_code == 409
        (s.cache_dir / "p-vid").mkdir(parents=True, exist_ok=True)
        (s.cache_dir / "p-vid" / "k.bin").write_bytes(b"123")
        assert c.delete("/api/storage/caches/p-vid", headers=hdr).status_code == 409

        # H-15 & H-28: submit video job with large refs blob, verify stripped in list, verify delete cleans .meta.json + outputs row
        png_b64 = base64.b64encode(placeholder_png(8, 8, "x", 0)).decode()
        rv = c.post("/v1/videos", json={"model": "p-vid", "prompt": "blob test", "refs": [png_b64], "mask": png_b64},
                    headers=hdr)
        assert rv.status_code == 202
        jid = rv.json()["id"]
        for _ in range(100):
            j = c.get(f"/v1/videos/{jid}", headers=hdr).json()
            if j["status"] == "completed":
                break
            time.sleep(0.05)
        assert "refs" not in j["request"] and "mask" not in j["request"]
        meta_file = s.outputs_dir / "video" / (j["result"]["filename"] + ".meta.json")
        assert meta_file.is_file()
        assert core.db.one("SELECT 1 FROM outputs WHERE id=?", (jid,)) is not None
        assert c.delete(f"/v1/videos/{jid}", headers=hdr).status_code == 200
        assert not meta_file.exists()
        assert core.db.one("SELECT 1 FROM outputs WHERE id=?", (jid,)) is None


# ---- H-16: Strict input validation in OpenAI & Anthropic ----
def test_h16_sampling_cap_tokens_and_anthropic_validation():
    t_greedy = _sample_target(greedy=True)
    with pytest.raises(APIError) as e1:
        apply_sampling({"temperature": "hot"}, t_greedy, "reject", [])
    assert e1.value.status == 400
    with pytest.raises(APIError) as e2:
        apply_sampling({"temperature": float("nan")}, t_greedy, "clamp", [])
    assert e2.value.status == 400
    with pytest.raises(APIError) as e3:
        apply_sampling({"temperature": 0, "top_k": 40}, t_greedy, "reject", [])
    assert e3.value.status == 400

    with pytest.raises(APIError) as e4:
        cap_tokens({"max_tokens": 0}, t_greedy)
    assert e4.value.status == 400
    with pytest.raises(APIError) as e5:
        cap_tokens({"max_tokens": "big"}, t_greedy)
    assert e5.value.status == 400

    with pytest.raises(APIError) as e6:
        to_openai({"messages": ["not-a-dict"], "max_tokens": 10}, t_greedy, [])
    assert e6.value.status == 400
    with pytest.raises(APIError) as e7:
        to_openai({"messages": [{"role": "user", "content": ["bad-block"]}], "max_tokens": 10}, t_greedy, [])
    assert e7.value.status == 400


# ---- H-21, H-22, H-23: Metrics auth/escaping, login lockout, session/key revocation, OIDC role, KeyPatch, TOTP leak ----
def test_h21_h22_h23_auth_hardening_and_metrics(tmp_path, monkeypatch):
    monkeypatch.setenv("MOATGATE_LOGIN_MAX_ATTEMPTS", "3")
    s = make_settings(tmp_path)
    with TestClient(create_app(s)) as c:
        # H-21: /metrics requires auth by default
        assert c.get("/metrics").status_code == 401
        _, admin = _admin_key(c, name="admin")
        assert c.get("/metrics", headers=admin).status_code == 200

        # H-23: API key named "admin" must NOT see real admin user's TOTP status
        c.app.state.db.execute("UPDATE users SET totp_enabled=1 WHERE username='admin'")
        assert c.get("/api/auth/me", headers=admin).json()["totp_enabled"] is False
        assert c.get("/api/auth/totp", headers=admin).json()["enabled"] is False
        c.app.state.db.execute("UPDATE users SET totp_enabled=0 WHERE username='admin'")

        # H-23: KeyPatch rejects rate_limit_rpm=0 and allows clearing optional fields to None
        rk = c.post("/api/keys", json={"name": "lim", "rate_limit_rpm": 5, "expires": time.time() + 3600},
                    headers=admin).json()
        kid = rk["id"]
        assert c.patch(f"/api/keys/{kid}", json={"rate_limit_rpm": 0}, headers=admin).status_code == 422
        cleared = c.patch(f"/api/keys/{kid}", json={"rate_limit_rpm": None, "expires": None}, headers=admin)
        assert cleared.status_code == 200
        assert cleared.json()["rate_limit_rpm"] is None and cleared.json()["expires"] is None

        # H-22: OIDC rejects invalid default_role
        assert c.put("/api/auth/oidc", json={"default_role": "supergod"}, headers=admin).status_code == 400
        assert c.put("/api/auth/oidc", json={"default_role": "viewer"}, headers=admin).status_code == 200

        # H-22: delete_user revokes owned API keys
        assert c.post("/api/users", json={"username": "tempu", "password": "password123", "role": "user"},
                      headers=admin).status_code == 201
        uk = c.post("/api/keys", json={"name": "ukey", "owner": "tempu", "scopes": {"admin": False}},
                    headers=admin).json()["key"]
        assert c.get("/api/auth/me", headers={"Authorization": f"Bearer {uk}"}).status_code == 200
        assert c.delete("/api/users/tempu", headers=admin).status_code == 200
        assert c.get("/api/auth/me", headers={"Authorization": f"Bearer {uk}"}).status_code == 401

        # H-22: password change revokes existing sessions
        csrf = _login(c, "admin", ADMIN_PW)
        assert c.get("/api/auth/me").status_code == 200
        assert c.post("/api/auth/password", json={"current_password": ADMIN_PW, "password": "new-admin-password"},
                      headers=csrf).status_code == 200
        assert c.get("/api/auth/me").status_code == 401  # old session cookie invalidated!

        # H-22: login brute-force lockout (3 wrong attempts -> 429)
        for _ in range(3):
            r = c.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"})
            assert r.status_code == 401
        r_lock = c.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"})
        assert r_lock.status_code == 429


# ---- H-24: RedactFilter tracebacks & headers ----
def test_h24_redact_filter_and_tracebacks():
    sample = "Authorization: Bearer my-secret-jwt password='p123' sk-mg-deadbeef-SECRETVAL hf_abcdefghij"
    out = redact(sample)
    assert "my-secret-jwt" not in out
    assert "p123" not in out
    assert "SECRETVAL" not in out
    assert "hf_abcdefghij" not in out
    assert "sk-mg-deadbeef-<redacted>" in out

    flt = RedactFilter()
    try:
        raise RuntimeError("leaked Bearer topsecret999 and hf_1234567890")
    except RuntimeError:
        import sys
        rec = logging.LogRecord("moatgate.test", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
    flt.filter(rec)
    assert rec.exc_info is None
    assert rec.exc_text is not None
    assert "topsecret999" not in rec.exc_text
    assert "hf_1234567890" not in rec.exc_text

    setup_logging("INFO")
    assert any(isinstance(f, RedactFilter) for f in logging.getLogger("uvicorn.access").filters)
    assert any(isinstance(f, RedactFilter) for f in logging.getLogger("httpx").filters)


# ---- H-25, H-26, H-27, H-29(git) ----
def test_h25_h26_h27_h29_misc_hardening(tmp_path):
    # H-25: non-sequential device_id parsing & hwmon matching
    snap = json.dumps({
        "device_info": [
            {"board_info": {"device_id": 2, "board_type": "p150a"}, "connected_devices": [{"remote_device_id": 5}]},
            {"board_info": {"device_id": 5, "board_type": "p150a"}, "connected_devices": [{"remote_device_id": 2}]},
        ]
    })
    cards, links, _ = _parse_ttsmi_snapshot(snap)
    assert [c.index for c in cards] == [2, 5]
    assert [(l.a, l.b) for l in links] == [(2, 5)]
    matched = match_hwmon_to_cards([0, 1], [{"card_index": 1, "temp_c": 51.0}, {"card_index": 0, "temp_c": 42.0}])
    assert matched[0]["temp_c"] == 42.0 and matched[1]["temp_c"] == 51.0

    # H-26: invalid close_marker / open_failure regexes rejected at Manifest validation
    with pytest.raises(Exception):
        Manifest.model_validate({
            "schema": 1, "id": "bad-re", "version": "1.0.0", "display_name": "Bad",
            "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["x"],
            "runtime": {"entry": ["python"], "close_marker": "[unclosed"},
            "topologies": [{"name": "c1", "cards": 1}], "licence": {"spdx": "Apache-2.0"},
        })

    # H-29: fetch_git rejects option-injection repo_url
    with pytest.raises(FetchError):
        fetch_git("--upload-pack=evil", "deadbeef", tmp_path / "dest", None)

    # H-27: Gateway cleanup_instance clears sticky routing maps
    s = make_settings(tmp_path)
    app = create_app(s)
    gw = app.state.core.gateway
    gw._conv_owner["m"] = {"c1": "inst-a", "c2": "inst-b"}
    gw._assigned_convs["inst-a"] = 1
    gw._inflight_tokens["inst-a"] = 500
    gw.cleanup_instance("inst-a")
    assert "inst-a" not in gw._assigned_convs
    assert "inst-a" not in gw._inflight_tokens
    assert gw._conv_owner["m"] == {"c2": "inst-b"}


# ---- H-10, H-11, H-27(singleflight), H-28(prune sidecar), H-30(override links preservation) ----
def test_h10_h11_h28_h30_store_controller_prune_and_override(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "p-alpha", {
        "schema": 1, "id": "p-alpha", "version": "1.0.0", "display_name": "P Alpha",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["p-alpha"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes"]},
        "topologies": [{"name": "c1", "cards": 1}], "licence": {"spdx": "Apache-2.0"},
    })
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=2, fake_links="auto")
    with TestClient(create_app(s)) as c:
        _, hdr = _admin_key(c)
        core = c.app.state.core

        # H-30: PUT /api/inventory/override with only disabled preserves custom links
        r1 = c.put("/api/inventory/override", json={"links": [[0, 1]], "disabled": []}, headers=hdr)
        assert r1.status_code == 200 and len(r1.json()["links"]) == 1
        r2 = c.put("/api/inventory/override", json={"disabled": [1]}, headers=hdr)
        assert r2.status_code == 200
        assert len(r2.json()["links"]) == 1
        assert [cd["enabled"] for cd in r2.json()["cards"]] == [True, False]
        assert c.delete("/api/inventory/override", headers=hdr).status_code == 200

        # H-28: prune_outputs removes .meta.json sidecars too
        img_f = s.outputs_dir / "images" / "old.png"
        img_f.write_bytes(b"PNGDATA")
        meta_f = s.outputs_dir / "images" / "old.png.meta.json"
        meta_f.write_text('{"ai_generated":true}', encoding="utf-8")
        core.db.execute(
            "INSERT INTO outputs(id,kind,model,prompt,path,mime,size_bytes,metadata_json,pinned,principal,created) "
            "VALUES('old1','image','m','p',?,'image/png',7,'{}',0,'admin',?)",
            (str(img_f), time.time() - 10 * 86400),
        )
        pr = c.post("/api/storage/outputs/prune", json={"older_than_days": 1}, headers=hdr)
        assert pr.status_code == 200 and pr.json()["deleted"] == 1
        assert not img_f.exists() and not meta_f.exists()

        # H-11: shutting_down guard rejects apply() cleanly
        core.controller._shutting_down = True
        with pytest.raises(RuntimeError, match="shutting down"):
            asyncio.run(core.controller.apply(Plan(assignments=[])))
        core.controller._shutting_down = False


# ---- H2-01: Operator/plugin env prefixes survive clean_subprocess_env while secrets are stripped ----
def test_h2_01_operator_env_prefixes_survive_and_secrets_stripped(monkeypatch):
    operator_vars = {
        "MOATGATE_QWEN38_FLASH_NEXT_CMD": "/usr/local/bin/q38",
        "MOATGATE_DF2_MAX_B": "8",
        "MOATGATE_PLAIN_MAX_B": "32",
        "FLASH_CODE_DIR": "/opt/flash",
        "Q4_CODE_DIR": "/opt/q4",
        "Q4_QUANT": "bf4_bf8",
        "Q38_WORK_DIR": "/opt/q38",
        "LTX_WORK_DIR": "/opt/ltx",
        "H3_ROOT_DIR": "/opt/h3",
        "DRAMA3_WORK_DIR": "/opt/drama3",
        "MOATGATE_H3_QUANT_CMD": "/opt/h3/quant.sh",
        "MOATGATE_MUSIC3_QUANT_CMD": "/opt/mm3/quant.sh",
        "MOATGATE_H3IMG_QUANT_CMD": "/opt/h3img/quant.sh",
        "TT_LOGGER_LEVEL": "INFO",
        "TT_METAL_INSPECTOR": "0",
        "QWEN38_FN_CACHE_DIR": "/var/cache/q38",
        "Q4_CACHE_DIR": "/var/cache/q4",
        "MOATGATE_FAKE_FAIL_OPEN": "1",
        "TTNN_CONFIG_OVERRIDES": "{}",
        "H3IMG_WORK_DIR": "/opt/h3img",
        "MM3_WORK_DIR": "/opt/mm3",
        "SEEDVR2_WORK_DIR": "/opt/seedvr2",
        "QWEN4_DIR": "/opt/models/qwen4",
        "QWEN_CACHE": "/var/cache/qwen",
        "INK_LMH_AF": "64",
        "SERVE_MAX_CTX": "auto",
        "DF2_MAXC": "768",
        "PFL_MM2D": "1",
        "QI21_WORK_DIR": "/opt/qi21",
        "H2_WORK_DIR": "/opt/h2",
        "WHISPER_MODEL": "large-v3",
    }
    secret_vars = {
        "MOATGATE_ADMIN_PASSWORD": "super-secret-pw",
        "MOATGATE_OIDC_CLIENT_SECRET": "oidc-secret",
        "MOATGATE_AUTH_TOKEN": "tok-123",
        "HF_TOKEN": "hf_secret_token",
        "TT_API_KEY": "tt-api-key",
        "FLASH_PRIVATE_KEY": "priv-key",
        "QWEN_CREDENTIAL": "cred-val",
        "CUSTOM_API_KEY": "ak-secret",
        "MY_DB_PASSWORD": "db-pw",
        "JWT_SECRET": "jwt-sec",
    }
    for k, v in {**operator_vars, **secret_vars, "RANDOM_UNRELATED_VAR": "dropme", "TT_METAL_HOME": "/opt/tt"}.items():
        monkeypatch.setenv(k, v)

    env = clean_subprocess_env()
    for k, v in operator_vars.items():
        assert env.get(k) == v, f"operator env var {k} was dropped"
    for k in secret_vars:
        assert k not in env, f"secret env var {k} leaked"
    assert "RANDOM_UNRELATED_VAR" not in env
    assert env.get("TT_METAL_HOME") == "/opt/tt"

    strict_env = clean_subprocess_env(strict=True)
    assert strict_env.get("TT_METAL_HOME") == "/opt/tt"
    assert "FLASH_CODE_DIR" not in strict_env
    assert "MOATGATE_DF2_MAX_B" not in strict_env
    for k in secret_vars:
        assert k not in strict_env


# ---- H2-02: Per-(IP, user) + per-IP login throttling and bounded/pruned _auth_fails ----
def test_h2_02_login_throttle_per_ip_and_bounded_buckets(tmp_path, monkeypatch):
    monkeypatch.setenv("MOATGATE_LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("MOATGATE_AUTH_FAIL_MAX_BUCKETS", "20")
    s = make_settings(tmp_path)
    app = create_app(s)

    with TestClient(app, client=("10.1.1.1", 50000)) as client_a, \
            TestClient(app, client=("10.99.99.99", 50001)) as client_b, \
            TestClient(app, client=("10.2.2.2", 50002)) as client_c:
        # 3 failed attempts from client A lock out client A for admin
        for _ in range(3):
            r = client_a.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"})
            assert r.status_code == 401
        assert client_a.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PW}).status_code == 429

        # Client B from a different IP can still log in as admin (no unauthenticated lockout DoS)
        r_b = client_b.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PW})
        assert r_b.status_code == 200, r_b.text

        # Client C spraying nonexistent usernames hits per-IP rate limit (3 * 3 = 9 attempts)
        for i in range(9):
            r = client_c.post("/api/auth/login", json={"username": f"nonexistent-{i}", "password": "bad"})
            assert r.status_code == 401
        r_spray = client_c.post("/api/auth/login", json={"username": "nonexistent-99", "password": "bad"})
        assert r_spray.status_code == 429

        # _auth_fails is strictly bounded to MOATGATE_AUTH_FAIL_MAX_BUCKETS and prunes expired entries
        store = app.state.auth
        for i in range(60):
            store.record_auth_failure(f"login:ip:192.0.2.{i}:user{i}")
        assert len(store._auth_fails) <= 20

        # Insert a stale expired bucket and verify it is pruned
        from collections import deque
        store._auth_fails["login:ip:stale:ghost"] = deque([time.monotonic() - 1000.0])
        store.check_auth_throttle("login:ip:stale:ghost")
        assert "login:ip:stale:ghost" not in store._auth_fails


# ---- H2-03: Index _read manual redirect validation (no downgrade, no internal SSRF, max 5 hops) ----
def test_h2_03_index_redirect_validation(monkeypatch):
    import httpx as _httpx

    class _FakeResp:
        def __init__(self, status_code: int, headers: dict[str, str] | None = None, body: bytes = b""):
            self.status_code = status_code
            self.headers = headers or {}
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            if self.status_code >= 400:
                raise _httpx.HTTPStatusError("err", request=None, response=None)

        def iter_bytes(self):
            if self._body:
                yield self._body

    def _run_redirects(route_map: dict[str, _FakeResp]):
        seen_calls = []

        def _fake_stream(method, url, timeout=30, follow_redirects=True):
            assert follow_redirects is False, "_read must set follow_redirects=False"
            seen_calls.append(url)
            return route_map[url]

        monkeypatch.setattr(_httpx, "stream", _fake_stream)
        return seen_calls

    # Valid relative + HTTPS redirect succeeds
    calls = _run_redirects({
        "https://example.com/idx/index.json": _FakeResp(302, {"location": "/v2/index.json"}),
        "https://example.com/v2/index.json": _FakeResp(301, {"location": "https://cdn.example.com/index.json"}),
        "https://cdn.example.com/index.json": _FakeResp(200, body=b'{"schema":1}'),
    })
    assert _read("https://example.com/idx", "index.json") == b'{"schema":1}'
    assert calls == [
        "https://example.com/idx/index.json",
        "https://example.com/v2/index.json",
        "https://cdn.example.com/index.json",
    ]

    # https -> http downgrade refused
    _run_redirects({
        "https://example.com/idx/index.json": _FakeResp(302, {"location": "http://example.com/index.json"}),
    })
    with pytest.raises(ValueError, match="https"):
        _read("https://example.com/idx", "index.json")

    # Redirect to internal metadata / loopback / localhost / file:// refused
    for bad_loc in (
        "https://169.254.169.254/latest/meta-data",
        "https://127.0.0.1/index.json",
        "https://[::1]/index.json",
        "https://localhost/index.json",
        "file:///etc/passwd",
    ):
        _run_redirects({
            "https://example.com/idx/index.json": _FakeResp(302, {"location": bad_loc}),
        })
        with pytest.raises(ValueError):
            _read("https://example.com/idx", "index.json")

    # Redirect missing Location refused
    _run_redirects({
        "https://example.com/idx/index.json": _FakeResp(302, {}),
    })
    with pytest.raises(ValueError, match="Location"):
        _read("https://example.com/idx", "index.json")

    # Exceeding 5 redirect hops refused
    chain = {
        f"https://example.com/h{i}/index.json": _FakeResp(302, {"location": f"https://example.com/h{i + 1}/index.json"})
        for i in range(6)
    }
    _run_redirects(chain)
    with pytest.raises(ValueError, match="redirects"):
        _read("https://example.com/h0", "index.json")

