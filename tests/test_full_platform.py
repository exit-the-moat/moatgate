"""End-to-end tests for the upgraded Moatgate control plane, bridge adapters, RBAC, storage, and provenance."""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from moatgate.app import create_app
from moatgate_runner import Runner
from moatgate_runner.bridge import CliJobAdapter, HttpBridgeAdapter

from conftest import ADMIN_PW, make_settings
from helpers import apply, download_all


def _write_plugin(root: Path, pid: str, data: dict) -> Path:
    d = root / pid
    d.mkdir(parents=True, exist_ok=True)
    (d / "moatgate.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return d


def _admin_headers(client: TestClient) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"password": ADMIN_PW})
    assert r.status_code == 200
    r = client.post("/api/keys", json={"name": "plat-admin", "scopes": {"admin": True}},
                    headers={"x-moatgate-csrf": "1"})
    assert r.status_code == 201, r.text
    client.cookies.clear()
    return {"Authorization": f"Bearer {r.json()['key']}"}


def test_host_health_telemetry_diagnose_storage_and_smoke(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "pchat", {
        "schema": 1, "id": "pchat", "version": "1.0.0", "display_name": "PChat",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["pchat"],
        "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "chat"]},
        "topologies": [{"name": "1card", "cards": 1}],
        "models": [{"repo": "org/pchat-weights", "revision": "main", "licence": "Apache-2.0"}],
        "build": {"kind": "runtime", "steps": ["echo build"]},
        "licence": {"spdx": "Apache-2.0"},
    })
    (_write_plugin(pdir, "pchat", {
        "schema": 1, "id": "pchat", "version": "1.0.0", "display_name": "PChat",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["pchat"],
        "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "chat"]},
        "topologies": [{"name": "1card", "cards": 1}],
        "models": [{"repo": "org/pchat-weights", "revision": "main", "licence": "Apache-2.0"}],
        "build": {"kind": "runtime", "steps": ["echo build"]},
        "licence": {"spdx": "Apache-2.0"},
    }) / "build").mkdir(exist_ok=True)
    (pdir / "pchat" / "build" / "build.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=2)
    with TestClient(create_app(s)) as c:
        hdr = _admin_headers(c)
        # Host health
        hh = c.get("/api/host/health", headers=hdr)
        assert hh.status_code == 200
        assert hh.json()["tenstorrent"]["cards_count"] == 2

        # Telemetry sample + pause/resume + diagnose
        c.app.state.core.telemetry.sample_once()
        th = c.get("/api/telemetry/history?minutes=60", headers=hdr).json()
        assert len(th["data"]) >= 2

        p_res = c.post("/api/telemetry/pause?seconds=30", headers=hdr).json()
        assert p_res["paused"] is True
        r_res = c.post("/api/telemetry/resume", headers=hdr).json()
        assert r_res["paused"] is False

        diag = c.post("/api/cards/diagnose", json={}, headers=hdr).json()
        assert len(diag["checks"]) >= 3

        # Smoke test & build listing
        smoke = c.post("/api/plugins/pchat/smoke", headers=hdr)
        assert smoke.status_code == 200 and smoke.json()["ok"] is True

        plug = c.app.state.core.registry.get("pchat")
        bres = asyncio.run(c.app.state.core.builder.build("pchat", "1.0.0", plug.manifest, plug.path, "admin"))
        assert bres["ok"] is True
        builds = c.get("/api/builds", headers=hdr).json()["data"]
        assert len(builds) == 1
        assert "skipped executing" in "\n".join(c.get(f"/api/builds/{builds[0]['id']}", headers=hdr).json()["log_tail"])

        # Storage inspection + safe deletion + prune
        download_all(c, hdr)
        apply(c, hdr, [{"plugin": "pchat", "topology": "1card", "cards": [0]}], name="one")

        idle_w = s.models_dir / "org" / "unused-model@main"
        idle_w.mkdir(parents=True)
        (idle_w / "weights.bin").write_bytes(b"abc123")
        idle_c = s.cache_dir / "oldcache"
        idle_c.mkdir(parents=True)
        (idle_c / "cache.bin").write_bytes(b"cache")

        st = c.get("/api/storage", headers=hdr).json()
        weight_ids = {w["id"]: w for w in st["weights"]}
        assert weight_ids["org/pchat-weights@main"]["in_use"] is True
        assert weight_ids["org/unused-model@main"]["in_use"] is False

        # Cannot delete active weights (409)
        assert c.delete("/api/storage/weights/org/pchat-weights@main", headers=hdr).status_code == 409
        # Can delete unused weights & cache
        assert c.delete("/api/storage/weights/org/unused-model@main", headers=hdr).status_code == 200
        assert c.delete("/api/storage/caches/oldcache", headers=hdr).status_code == 200


def test_prefix_routing_suggested_presets_and_card_reserve(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "pchat", {
        "schema": 1, "id": "pchat", "version": "1.0.0", "display_name": "PChat",
        "modality": "chat", "api": ["POST /v1/chat/completions"], "model_names": ["pchat"],
        "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "chat"]},
        "topologies": [{"name": "1card", "cards": 1}],
        "licence": {"spdx": "Apache-2.0"},
    })
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=3)
    with TestClient(create_app(s)) as c:
        hdr = _admin_headers(c)
        # Suggested presets: default uses all 3 cards + includes "Leave 1 card free" variant; reserve_free=1 leaves >=1 free
        all_sug = c.get("/api/plans/suggested", headers=hdr).json()["data"]
        assert any(len(sp["assignments"]) == 3 for sp in all_sug)
        res_sug = c.get("/api/plans/suggested?reserve_free=1", headers=hdr).json()["data"]
        assert all(len({card for a in sp["assignments"] for card in a["cards"]}) <= 2 for sp in res_sug)

        # Deploy 2 replicas (cards 0 and 1, leaving card 2 free!)
        apply(c, hdr, [
            {"plugin": "pchat", "topology": "1card", "cards": [0]},
            {"plugin": "pchat", "topology": "1card", "cards": [1]},
        ], name="two-copies-one-free")
        assert len(c.app.state.core.controller.busy_cards()) == 2
        assert 2 not in c.app.state.core.controller.busy_cards()

        # Repeated requests with same prefix hit the same replica -> prefix_hits >= 2
        payload = {"model": "pchat", "messages": [{"role": "system", "content": "Shared sys prompt"},
                                                   {"role": "user", "content": "hello"}]}
        for _ in range(3):
            r = c.post("/v1/chat/completions", json=payload, headers=hdr)
            assert r.status_code == 200
        tel = c.get("/api/telemetry", headers=hdr).json()
        assert tel["prefix_routing"]["hits"] >= 2

        # Hard-exclude card 2 via inventory override
        ov = c.put("/api/inventory/override", json={"disabled": [2]}, headers=hdr).json()
        assert ov["cards"][2]["enabled"] is False


def test_provenance_outputs_conversations_and_job_progress_cancel(tmp_path):
    pdir = tmp_path / "plugins"
    for pid, mod, route in (
        ("pimg", "image", "POST /v1/images/generations"),
        ("pvid", "video", "POST /v1/videos"),
        ("pmus", "music", "POST /v1/audio/music"),
    ):
        _write_plugin(pdir, pid, {
            "schema": 1, "id": pid, "version": "1.0.0", "display_name": pid,
            "modality": mod, "api": [route], "model_names": [pid], "fake": True,
            "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", mod]},
            "topologies": [{"name": "card", "cards": 0}],
            "licence": {"spdx": "Apache-2.0", "ai_disclosure": True},
        })
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=1, fake_speed=0.05)
    with TestClient(create_app(s)) as c:
        hdr = _admin_headers(c)
        apply(c, hdr, [
            {"plugin": "pimg", "topology": "card", "cards": []},
            {"plugin": "pvid", "topology": "card", "cards": []},
            {"plugin": "pmus", "topology": "card", "cards": []},
        ], name="media")

        # Image generation -> PNG tEXt provenance + sidecar + /api/outputs
        ir = c.post("/v1/images/generations", json={"model": "pimg", "prompt": "teal horizon"}, headers=hdr).json()
        img_name = ir["data"][0]["url"].rsplit("/", 1)[-1]
        img_path = s.outputs_dir / "images" / img_name
        raw_png = img_path.read_bytes()
        assert b"Moatgate-Provenance" in raw_png and b"ai_generated" in raw_png
        assert img_path.with_name(img_path.name + ".meta.json").is_file()

        # Music generation -> WAV RIFF LIST/INFO provenance + /api/outputs
        mr = c.post("/v1/audio/music", json={"model": "pmus", "caption": "synth", "duration_s": 5}, headers=hdr)
        assert mr.status_code == 202
        mid = mr.json()["id"]
        for _ in range(60):
            mj = c.get(f"/v1/audio/music/{mid}", headers=hdr).json()
            if mj["status"] == "completed":
                break
            time.sleep(0.05)
        assert mj["status"] == "completed"
        wav_path = s.outputs_dir / "audio" / mj["result"]["filename"]
        assert b"LIST" in wav_path.read_bytes() and b"INFO" in wav_path.read_bytes()

        # Outputs gallery list / pin / prune / delete
        outs = c.get("/api/outputs", headers=hdr).json()["data"]
        assert len(outs) >= 2
        img_out = next(o for o in outs if o["kind"] == "image")
        pinned = c.patch(f"/api/outputs/{img_out['id']}", json={"pinned": True}, headers=hdr).json()
        assert pinned["pinned"] is True
        pruned = c.post("/api/storage/outputs/prune", json={"older_than_days": 0.0}, headers=hdr).json()
        assert pruned["deleted"] >= 1
        # Pinned output must survive pruning!
        remaining = c.get("/api/outputs", headers=hdr).json()["data"]
        assert any(o["id"] == img_out["id"] for o in remaining)
        assert c.delete(f"/api/outputs/{img_out['id']}", headers=hdr).status_code == 200

        # Video job cancel mid-run
        vr = c.post("/v1/videos", json={"model": "pvid", "prompt": "cancel me"}, headers=hdr)
        vid = vr.json()["id"]
        c.delete(f"/v1/videos/{vid}", headers=hdr)
        vj = c.get(f"/v1/videos/{vid}", headers=hdr).json()
        assert vj["status"] in ("cancelled", "completed")

        # Persistent chat conversations CRUD
        conv = c.post("/api/conversations", json={"title": "My chat", "model": "qwen", "messages": [{"role": "user", "content": "hi"}]},
                      headers=hdr).json()
        cid = conv["id"]
        assert len(c.get("/api/conversations", headers=hdr).json()["data"]) == 1
        c.put(f"/api/conversations/{cid}", json={"title": "Renamed", "model": "qwen",
                                                  "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]},
              headers=hdr)
        assert c.get(f"/api/conversations/{cid}", headers=hdr).json()["title"] == "Renamed"
        c.delete(f"/api/conversations/{cid}", headers=hdr)
        assert c.get(f"/api/conversations/{cid}", headers=hdr).status_code == 404


def test_rbac_users_oidc_and_drama3_428_guardrail(tmp_path):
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
    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=1)
    with TestClient(create_app(s)) as c:
        hdr = _admin_headers(c)

        # Drama 3 hosted-service 428 guardrail blocks creating non-admin key or non-admin user first!
        k428 = c.post("/api/keys", json={"name": "guest", "scopes": {"admin": False}}, headers=hdr)
        assert k428.status_code == 428
        u428 = c.post("/api/users", json={"username": "alice", "password": "password123", "role": "user"}, headers=hdr)
        assert u428.status_code == 428
        s428 = c.put("/api/models/drama3/settings", json={"allowed_for": "organisation"}, headers=hdr)
        assert s428.status_code == 428

        # Acknowledge operator terms -> 428 lifts cleanly!
        ack = c.post("/api/licences/drama3/acknowledge",
                     json={"only_me": False, "operator_terms_accepted": True}, headers=hdr)
        assert ack.status_code == 200 and ack.json()["operator_terms_accepted"] == 1

        k201 = c.post("/api/keys", json={"name": "guest", "scopes": {"admin": False}}, headers=hdr)
        assert k201.status_code == 201
        u201 = c.post("/api/users", json={"username": "alice", "password": "password123", "role": "user", "email": "a@b.c"},
                      headers=hdr)
        assert u201.status_code == 201

        # Alice logs in as role="user": allowed on /api/conversations, forbidden (403) on /api/users
        c.cookies.clear()
        login_a = c.post("/api/auth/login", json={"username": "alice", "password": "password123"})
        assert login_a.status_code == 200 and login_a.json()["role"] == "user"
        me_a = c.get("/api/auth/me").json()
        assert me_a["name"] == "alice" and me_a["role"] == "user" and me_a["is_admin"] is False
        assert c.get("/api/users").status_code == 403
        assert c.get("/api/conversations").status_code == 200

        # Admin OIDC config roundtrip (secret is write-only)
        oidc_put = c.put("/api/auth/oidc", json={
            "enabled": True, "issuer_url": "https://idp.example.com", "client_id": "cid-1",
            "client_secret": "super-secret", "default_role": "viewer",
        }, headers=hdr).json()
        assert oidc_put["enabled"] is True and oidc_put["client_secret_set"] is True
        assert "super-secret" not in json.dumps(oidc_put)


def test_real_bridge_adapters(tmp_path):
    # 1. HttpBridgeAdapter against a real loopback HTTP backend script
    backend_py = tmp_path / "echo_backend.py"
    backend_py.write_text(
        "import json, os, sys\n"
        "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200); self.end_headers(); self.wfile.write(b'{\"ok\":true}')\n"
        "    def do_POST(self):\n"
        "        n = int(self.headers.get('content-length','0'))\n"
        "        body = json.loads(self.rfile.read(n))\n"
        "        self.send_response(200); self.send_header('content-type','application/json'); self.end_headers()\n"
        "        self.wfile.write(json.dumps({'echo_model': body.get('model')}).encode())\n"
        "    def log_message(self, *a): pass\n"
        "ThreadingHTTPServer(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()\n",
        encoding="utf-8",
    )
    r = Runner("test-http-bridge")
    hb = HttpBridgeAdapter(r, cmd_env_var="MOATGATE_TEST_HTTP_CMD", script_candidates=[backend_py],
                           routes=("/v1/chat/completions",))
    hb.load(r)
    r.set_ready()
    try:
        with TestClient(r.app) as rc:
            resp = rc.post("/v1/chat/completions", json={"model": "qwen38", "messages": []})
            assert resp.status_code == 200 and resp.json()["echo_model"] == "qwen38"
    finally:
        hb.stop_backend()

    # 2. CliJobAdapter against a stub Python CLI harness reporting progress
    cli_py = tmp_path / "stub_gen.py"
    cli_py.write_text(
        "import argparse, json\n"
        "ap = argparse.ArgumentParser()\n"
        "ap.add_argument('--request'); ap.add_argument('--output')\n"
        "a = ap.parse_args()\n"
        "print('MOATGATE_PROGRESS 2/4 denoising', flush=True)\n"
        "with open(a.output, 'wb') as f: f.write(b'FAKEVIDEO')\n",
        encoding="utf-8",
    )
    r2 = Runner("test-cli-bridge")
    cb = CliJobAdapter(r2, modality="video", cmd_env_var="MOATGATE_TEST_CLI_CMD",
                       script_candidates=[cli_py], default_out_ext="mp4", default_mime="video/mp4")
    cb.load(r2)
    r2.set_ready()
    out = asyncio.run(cb.execute_job({"prompt": "hi"}, job_id="vid_test1"))
    assert base64.b64decode(out["b64_data"]) == b"FAKEVIDEO"
    assert r2.jobs["vid_test1"]["status"] == "completed"


def test_totp_2fa_and_recovery_codes(tmp_path):
    from moatgate.totp import totp_code

    s = make_settings(tmp_path)
    with TestClient(create_app(s)) as c:
        csrf = {"x-moatgate-csrf": "1"}
        # Admin logs in via session and creates user 'bob'
        assert c.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PW}).status_code == 200
        assert c.post("/api/users", json={"username": "bob", "password": "bob-password-1", "role": "operator"},
                      headers=csrf).status_code == 201

        # Bob logs in without 2FA yet
        c.cookies.clear()
        assert c.post("/api/auth/login", json={"username": "bob", "password": "bob-password-1"}).status_code == 200
        assert c.get("/api/auth/me").json()["totp_enabled"] is False

        # Begin TOTP setup -> verify with real code -> obtain 8 recovery codes
        setup = c.post("/api/auth/totp/setup", headers=csrf)
        assert setup.status_code == 200
        sec = setup.json()["secret"]
        assert setup.json()["otpauth_uri"].startswith("otpauth://totp/")

        bad = c.post("/api/auth/totp/enable", json={"code": "000000"}, headers=csrf)
        assert bad.status_code == 400
        code_now = totp_code(sec)
        en = c.post("/api/auth/totp/enable", json={"code": code_now}, headers=csrf)
        assert en.status_code == 200 and en.json()["enabled"] is True
        recovery = en.json()["recovery_codes"]
        assert len(recovery) == 8

        # Clear session: password-only login must return 401 totp_required
        c.cookies.clear()
        no_totp = c.post("/api/auth/login", json={"username": "bob", "password": "bob-password-1"})
        assert no_totp.status_code == 401 and no_totp.json()["type"] == "totp_required" and no_totp.json()["totp_required"] is True

        # Immediate replay of exact step used at enable fails (anti-replay)
        replay = c.post("/api/auth/login", json={"username": "bob", "password": "bob-password-1", "totp_code": code_now})
        assert replay.status_code == 401

        # Single-use recovery code works once, then rejected on reuse
        ok_rec = c.post("/api/auth/login",
                        json={"username": "bob", "password": "bob-password-1", "totp_code": recovery[0]})
        assert ok_rec.status_code == 200 and ok_rec.json()["totp_enabled"] is True
        assert c.get("/api/auth/totp").json()["recovery_remaining"] == 7

        c.cookies.clear()
        reuse_rec = c.post("/api/auth/login",
                           json={"username": "bob", "password": "bob-password-1", "totp_code": recovery[0]})
        assert reuse_rec.status_code == 401

        # Login with another recovery code and disable TOTP
        assert c.post("/api/auth/login",
                      json={"username": "bob", "password": "bob-password-1", "totp_code": recovery[1]}).status_code == 200
        assert c.post("/api/auth/totp/disable",
                      json={"password": "bob-password-1", "code": recovery[2]}, headers=csrf).status_code == 200
        assert c.get("/api/auth/totp").json()["enabled"] is False


def test_real_ttsmi_660_parser():
    from moatgate.control.inventory import _parse_ttsmi_snapshot

    sample = json.dumps({
        "device_info": [
            {
                "board_info": {"board_type": "p150a", "pcie_speed": 3, "pcie_width": "16"},
                "telemetry": {"asic_temperature": "47.0", "power": " 32.0", "aiclk": " 800"},
                "firmwares": {"fw_bundle_version": "19.15.0.0"},
            },
            {
                "board_info": {"board_type": "p150a", "pcie_speed": 3, "pcie_width": "2"},
                "telemetry": {"asic_temperature": "46.8", "power": " 29.0", "aiclk": " 800"},
                "firmwares": {"fw_bundle_version": "19.15.0.0"},
            },
        ]
    })
    cards, _links, err = _parse_ttsmi_snapshot(sample)
    assert err is None and len(cards) == 2
    assert cards[0].pcie == "Gen3 x16" and cards[0].temp_c == 47.0 and cards[0].firmware == "19.15.0.0"
    assert cards[1].pcie == "Gen3 x2" and cards[1].temp_c == 46.8

