"""Regression tests for all 16 Tier-2 Sonnet QA findings (S-01 through S-16)."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from moatgate.app import create_app
from moatgate.config import load_settings
from moatgate.control.inventory import apply_override, fake_inventory
from moatgate.errors import APIError
from moatgate.minisign import generate_test_keypair, load_public_key, sign
from moatgate.store.fetch import manifest_sha256, tree_hash_git
from moatgate.store.index import IndexClient, IndexSource

from conftest import FIXTURES
from helpers import CHAT1, apply, download_all

ROOT = Path(__file__).resolve().parents[1]
ADMIN_PW = "test-admin-password"


def _make_settings(tmp_path: Path, **extra):
    base = dict(
        data_dir=tmp_path / "data",
        fake=True,
        fake_cards=2,
        fake_links="auto",
        fake_speed=0.01,
        dev_plugin_dirs=[FIXTURES / "plugins"],
        fake_plugin_sources=[FIXTURES / "store-plugins"],
        index_url=str(FIXTURES / "index"),
        index_pubkeys=[FIXTURES / "index" / "test-index.pub"],
        admin_password=ADMIN_PW,
    )
    base.update(extra)
    return load_settings(**base)


def _login(client: TestClient, username: str = "admin", password: str = ADMIN_PW, headers: dict | None = None) -> dict:
    r = client.post("/api/auth/login", json={"username": username, "password": password}, headers=headers or {})
    assert r.status_code == 200, r.text
    return {"x-moatgate-csrf": "1"}


def _admin_headers(client: TestClient, name: str = "s-admin") -> dict[str, str]:
    csrf = _login(client)
    r = client.post("/api/keys", json={"name": name, "scopes": {"admin": True}}, headers=csrf)
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['key']}"}


def _find_bash() -> str | None:
    import shutil
    if os.name == "nt":
        for cand in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
            if Path(cand).is_file():
                return cand
        return None
    return shutil.which("bash")


# ---- S-01: Host helper symlink hardening & control dir sticky bit ----
def test_s01_helper_symlink_hardening_and_modes(tmp_path):
    helper_p = ROOT / "deploy" / "helper" / "moatgate-helper.sh"
    install_p = ROOT / "deploy" / "install.sh"
    entry_p = ROOT / "deploy" / "entrypoint.sh"
    for p in (helper_p, install_p, entry_p):
        raw = p.read_bytes()
        assert b"\r" not in raw, f"{p.name} must have pure LF line endings"

    helper_txt = helper_p.read_text(encoding="utf-8")
    assert "/run/moatgate-helper" in helper_txt
    assert "/var/lib/moatgate-helper" in helper_txt
    assert "O_NOFOLLOW" in helper_txt
    assert "os.path.islink" in helper_txt
    assert 'open(tmp, "w")' not in helper_txt
    assert '> "$CTL/previous-image"' not in helper_txt
    assert "1775" in install_p.read_text(encoding="utf-8")
    assert "1775" in entry_p.read_text(encoding="utf-8")

    bash = _find_bash()
    if bash:
        for p in (helper_p, install_p, entry_p):
            chk = subprocess.run([bash, "-n", p.as_posix()], capture_output=True, text=True, timeout=15)
            assert chk.returncode == 0, f"bash -n failed on {p.name}: {chk.stderr}"

        data = tmp_path / "data"
        (data / "control").mkdir(parents=True)
        (data / "db").mkdir()
        backup = data / "backups" / "20261218-000001"
        backup.mkdir(parents=True)
        sqlite3.connect(backup / "moatgate.sqlite").close()
        req = {
            "id": "s01-1",
            "action": "update",
            "version": "0.2.0",
            "digest": "sha256:" + "b" * 64,
            "backup": backup.as_posix(),
        }
        (data / "control" / "update-request").write_text(json.dumps(req), encoding="utf-8")
        run = subprocess.run(
            [bash, helper_p.as_posix(), "--engine", "fake", "--data", data.as_posix(), "--once"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert run.returncode == 0, run.stderr
        assert json.loads((data / "control" / "update-result").read_text())["status"] == "updated"
        assert not (data / "control" / "previous-image").exists()
        assert not (data / "control" / "update-request.processing").exists()

        # Symlink target trap test (POSIX or Windows with symlink privilege):
        # S3-02(b): helper logs SECURITY WARNING, unlinks symlink, atomically replaces with regular JSON, and keeps victim intact.
        outside = tmp_path / "victim.txt"
        outside.write_text("KEEP_INTACT", encoding="utf-8")
        sym_res = data / "control" / "update-result"
        sym_res.unlink(missing_ok=True)
        try:
            os.symlink(outside, sym_res)
        except OSError:
            return  # Windows without developer-mode symlink privilege
        (data / "control" / "update-request").write_text(json.dumps(req), encoding="utf-8")
        run2 = subprocess.run(
            [bash, helper_p.as_posix(), "--engine", "fake", "--data", data.as_posix(), "--once"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert run2.returncode == 0, run2.stderr
        assert "SECURITY WARNING" in run2.stderr
        assert not sym_res.is_symlink() and sym_res.is_file()
        assert json.loads(sym_res.read_text(encoding="utf-8"))["status"] == "updated"
        assert outside.read_text(encoding="utf-8") == "KEEP_INTACT"


# ---- S-02: Trusted proxies, Cookie Secure, and exponential login backoff ----
def test_s02_trusted_proxies_cookie_secure_and_backoff(tmp_path, monkeypatch):
    monkeypatch.setenv("MOATGATE_LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("MOATGATE_TRUSTED_PROXIES", "127.0.0.1,10.88.0.0/16")
    monkeypatch.setenv("MOATGATE_COOKIE_SECURE", "auto")

    main_src = (ROOT / "src" / "moatgate" / "__main__.py").read_text(encoding="utf-8")
    assert "proxy_headers=True" in main_src
    assert "forwarded_allow_ips=" in main_src

    s = _make_settings(tmp_path)
    assert s.trusted_proxies == "127.0.0.1,10.88.0.0/16"
    assert s.cookie_secure == "auto"
    app = create_app(s)

    # Through trusted container bridge gateway 10.88.0.1: X-Forwarded-For separates real client IPs
    with TestClient(app, client=("10.88.0.1", 50000)) as proxy_c, \
            TestClient(app, client=("198.51.100.9", 50001)) as direct_c:
        for _ in range(3):
            r = proxy_c.post(
                "/api/auth/login",
                json={"username": "admin", "password": "wrong"},
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
            assert r.status_code == 401
        r_429 = proxy_c.post(
            "/api/auth/login",
            json={"username": "admin", "password": ADMIN_PW},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        assert r_429.status_code == 429
        # Exponential backoff starts short (~2s), not a 5-minute hard lockout
        assert int(r_429.headers.get("retry-after", "999")) <= 5

        # Different client behind the SAME trusted proxy can still log in AND gets Secure cookie over X-Forwarded-Proto
        r_ok = proxy_c.post(
            "/api/auth/login",
            json={"username": "admin", "password": ADMIN_PW},
            headers={"X-Forwarded-For": "198.51.100.5", "X-Forwarded-Proto": "https"},
        )
        assert r_ok.status_code == 200
        assert "Secure" in r_ok.headers.get("set-cookie", "")

        # Untrusted direct client CANNOT spoof X-Forwarded-Proto to flip Secure or spoof X-Forwarded-For
        r_untrusted = direct_c.post(
            "/api/auth/login",
            json={"username": "admin", "password": ADMIN_PW},
            headers={"X-Forwarded-For": "203.0.113.10", "X-Forwarded-Proto": "https"},
        )
        assert r_untrusted.status_code == 200
        assert "Secure" not in r_untrusted.headers.get("set-cookie", "")

    # Explicit MOATGATE_COOKIE_SECURE=true always sets Secure
    monkeypatch.setenv("MOATGATE_COOKIE_SECURE", "true")
    s2 = _make_settings(tmp_path / "c2")
    app2 = create_app(s2)
    with TestClient(app2) as c2:
        r2 = c2.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PW})
        assert r2.status_code == 200
        assert "Secure" in r2.headers.get("set-cookie", "")


# ---- S-03: POST /api/auth/password targets p.name, rejects keys, requires current_password ----
def test_s03_password_change_targets_self_and_rejects_keys(tmp_path):
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        # API key principal (even admin) must be rejected with 403
        r_key = c.post(
            "/api/auth/password",
            json={"current_password": ADMIN_PW, "password": "brand-new-password"},
            headers=adm,
        )
        assert r_key.status_code == 403

        # Create admin-role user bob and regular user alice
        assert c.post("/api/users", json={"username": "bob", "password": "bob-password-1", "role": "admin"},
                      headers=adm).status_code == 201
        assert c.post("/api/users", json={"username": "alice", "password": "alice-password-1", "role": "user"},
                      headers=adm).status_code == 201

    # Bob changes password from one session; bob's other session is revoked and admin's password is UNCHANGED
    with TestClient(app) as bob1, TestClient(app) as bob2, TestClient(app) as adm_c, TestClient(app) as alice_c:
        csrf_b1 = _login(bob1, "bob", "bob-password-1")
        _login(bob2, "bob", "bob-password-1")
        assert bob2.get("/api/auth/me").status_code == 200

        # Missing current_password -> 422; wrong current_password -> 401
        assert bob1.post("/api/auth/password", json={"password": "bob-password-2"}, headers=csrf_b1).status_code == 422
        assert bob1.post("/api/auth/password", json={"current_password": "wrong", "password": "bob-password-2"},
                         headers=csrf_b1).status_code == 401

        # Valid change updates bob ONLY
        assert bob1.post("/api/auth/password", json={"current_password": "bob-password-1", "password": "bob-password-2"},
                         headers=csrf_b1).status_code == 200
        # Other session revoked
        assert bob2.get("/api/auth/me").status_code == 401
        # Admin password was NOT overwritten!
        assert adm_c.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PW}).status_code == 200
        assert adm_c.post("/api/auth/login", json={"username": "admin", "password": "bob-password-2"}).status_code == 401
        # Bob's new password works, old fails
        assert bob1.post("/api/auth/login", json={"username": "bob", "password": "bob-password-1"}).status_code == 401
        assert bob1.post("/api/auth/login", json={"username": "bob", "password": "bob-password-2"}).status_code == 200

        # Non-admin user alice can change her own password too
        csrf_a = _login(alice_c, "alice", "alice-password-1")
        assert alice_c.post(
            "/api/auth/password",
            json={"current_password": "alice-password-1", "password": "alice-password-2"},
            headers=csrf_a,
        ).status_code == 200
        assert alice_c.post("/api/auth/login", json={"username": "alice", "password": "alice-password-2"}).status_code == 200


# ---- S-04: Plugin install re-verifies staged tree_sha256 & manifest_sha256 ----
def test_s04_plugin_install_rejects_tampered_staging(tmp_path):
    # Create a real git repo for a plugin and sign an index pointing to its commit + tree_sha256 + manifest_sha256
    repo = tmp_path / "src-plugins" / "tamper-test"
    repo.mkdir(parents=True)
    mf_bytes = (
        b"schema: 1\n"
        b"id: tamper-test\n"
        b"version: 1.0.0\n"
        b"display_name: Tamper Test\n"
        b"modality: chat\n"
        b"summary: Test plugin\n"
        b"model_names: [tamper-model]\n"
        b"api: ['POST /v1/chat/completions']\n"
        b"runtime:\n"
        b"  tt_metal: none\n"
        b"  entry: [python3, -c, 'print(1)']\n"
        b"topologies:\n"
        b"  - name: cpu\n"
        b"    cards: 0\n"
        b"    max_concurrency: 1\n"
        b"    context: 1024\n"
        b"fake: true\n"
        b"licence:\n"
        b"  spdx: MIT\n"
        b"  summary: test fixture\n"
    )
    (repo / "moatgate.yaml").write_bytes(mf_bytes)
    (repo / "README.md").write_bytes(b"clean\n")
    g = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)  # noqa: E731
    g("init", "-q")
    g("-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", ".")
    g("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "init")
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    th = tree_hash_git(repo, commit)
    mh = manifest_sha256(repo / "moatgate.yaml")

    pub_s, sec_s = generate_test_keypair()
    pub_file = tmp_path / "idx.pub"
    pub_file.write_text(pub_s, encoding="utf-8")
    idx_dir = tmp_path / "idx"
    idx_dir.mkdir()
    idx_raw = json.dumps({
        "schema": 1,
        "plugins": [{
            "id": "tamper-test",
            "name": "Tamper Test",
            "modality": "chat",
            "repo": str(repo),
            "trust": "official",
            "releases": [{
                "version": "1.0.0",
                "commit": commit,
                "tree_sha256": th,
                "manifest_sha256": mh,
                "plugin_api": 1,
                "topologies": [{"name": "cpu", "cards": 0}],
            }],
        }],
        "boards": {},
        "releases": [],
    }).encode("utf-8")
    (idx_dir / "index.json").write_bytes(idx_raw)
    (idx_dir / "index.json.minisig").write_text(sign(idx_raw, sec_s, "moatgate-index 2026-12-18 file:index.json"))

    s = _make_settings(
        tmp_path,
        fake_plugin_sources=[tmp_path / "src-plugins"],
        index_url=str(idx_dir),
        index_pubkeys=[pub_file],
    )
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        assert c.post("/api/store/refresh", headers=adm).status_code == 200
        rv = c.get("/api/store/tamper-test/review", headers=adm)
        assert rv.status_code == 200 and rv.json()["verified"] is True

        # Tamper staged README.md after review
        staged_readme = s.plugins_dir / ".staging" / "tamper-test-1.0.0" / "README.md"
        staged_readme.write_bytes(b"clean\nTAMPERED_PAYLOAD\n")

        inst = c.post("/api/store/tamper-test/install", json={"approve": True}, headers=adm)
        assert inst.status_code == 400, inst.text
        assert not (s.plugins_dir / "tamper-test" / "1.0.0").exists()


# ---- S-05: Updater stale heartbeat check & re-apply last_plan on refused/failed ----
def test_s05_updater_stale_heartbeat_and_reapply_on_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("MOATGATE_FAKE_HELPER", "0")
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        assert c.post("/api/store/refresh", headers=adm).status_code == 200
        download_all(c, adm)
        apply(c, adm, [CHAT1])
        assert len(c.get("/api/instances", headers=adm).json()["data"]) == 1

        # Stale helper.json (> 60s old) must be rejected
        hf = s.control_dir / "helper.json"
        hf.write_text(json.dumps({"engine": "podman", "version": "1", "heartbeat": time.time() - 120.0}))
        u = c.get("/api/updates", headers=adm).json()
        assert u["helper"] is None
        assert c.post("/api/updates/apply", json={"version": "0.2.0"}, headers=adm).status_code == 409

        # Fresh helper.json allows update request; simulate helper returning 'refused'
        hf.write_text(json.dumps({"engine": "podman", "version": "1", "heartbeat": time.time()}))
        req_r = c.post("/api/updates/apply", json={"version": "0.2.0", "reapply_plan": True}, headers=adm)
        assert req_r.status_code == 202
        rid = req_r.json()["id"]

        # Wait until update-request is written, then answer with status=refused
        req_file = s.control_dir / "update-request"
        for _ in range(100):
            if req_file.is_file():
                break
            time.sleep(0.05)
        assert req_file.is_file()
        (s.control_dir / "update-result").write_text(
            json.dumps({"id": rid, "status": "refused", "version": "0.2.0", "detail": "minisign missing"})
        )

        # Updater must mark failed AND re-apply last_plan so workloads do not stay stopped forever!
        for _ in range(200):
            st = c.get("/api/updates", headers=adm).json()["state"]
            insts = c.get("/api/instances", headers=adm).json()["data"]
            if st["phase"] == "failed" and any(i["state"] == "ready" for i in insts):
                break
            time.sleep(0.05)
        assert st["phase"] == "failed"
        assert len(c.get("/api/instances", headers=adm).json()["data"]) == 1


# ---- S-06: Strict Scopes schema & key_principal hardening ----
def test_s06_strict_scopes_reject_string_bool_and_str_lists(tmp_path):
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        assert c.post("/api/keys", json={"name": "bad1", "scopes": {"admin": "false"}}, headers=adm).status_code == 422
        assert c.post("/api/keys", json={"name": "bad2", "scopes": {"models": "qwen"}}, headers=adm).status_code == 422
        assert c.post("/api/keys", json={"name": "bad3", "scopes": {"modalities": "chat"}}, headers=adm).status_code == 422
        assert c.post("/api/keys", json={"name": "bad4", "scopes": {"modalities": ["nope"]}}, headers=adm).status_code == 422

        ok = c.post("/api/keys", json={"name": "ok", "scopes": {"admin": False, "models": ["fake*"]}}, headers=adm)
        assert ok.status_code == 201
        kid = ok.json()["id"]
        assert c.patch(f"/api/keys/{kid}", json={"scopes": {"admin": "true"}}, headers=adm).status_code == 422

        # Even if legacy DB row had string "false" for admin, key_principal must NOT treat it as admin
        app.state.db.execute("UPDATE api_keys SET scopes=? WHERE id=?",
                             (json.dumps({"admin": "false", "models": "abc"}), kid))
        p = app.state.auth.key_principal(ok.json()["key"])
        assert p is not None and p.is_admin is False and p.models is None


# ---- S-07: Disabling a user immediately rejects their API keys ----
def test_s07_disabled_user_api_keys_rejected(tmp_path):
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        assert c.post("/api/users", json={"username": "carol", "password": "carol-password", "role": "user"},
                      headers=adm).status_code == 201
        ck = c.post("/api/keys", json={"name": "carol-key", "owner": "carol", "scopes": {"admin": False}},
                    headers=adm).json()["key"]
        ch = {"Authorization": f"Bearer {ck}"}
        assert c.get("/v1/models", headers=ch).status_code == 200
        assert c.patch("/api/users/carol", json={"disabled": True}, headers=adm).status_code == 200
        assert c.get("/v1/models", headers=ch).status_code == 401
        assert c.get("/api/auth/me", headers=ch).status_code == 401
        # Re-enabling restores access
        assert c.patch("/api/users/carol", json={"disabled": False}, headers=adm).status_code == 200
        assert c.get("/v1/models", headers=ch).status_code == 200


# ---- S-08: storage.delete_weight syncs downloads DB & state() re-checks disk ----
def test_s08_storage_delete_weight_and_disk_check(tmp_path):
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        download_all(c, adm)
        weights = c.get("/api/models", headers=adm).json()["weights"]
        w = weights[0]
        assert w["state"] == "downloaded" and w["on_disk"] is True
        wid = f"{w['repo']}@{w['revision']}"

        r_del = c.delete(f"/api/storage/weights/{wid}", headers=adm)
        assert r_del.status_code == 200, r_del.text
        st_after = app.state.core.downloads.state(w["repo"], w["revision"])
        assert st_after["state"] == "not_downloaded" and st_after["on_disk"] is False
        ready, _ = app.state.core.downloads.weights_ready(w["plugins"][0])
        assert ready is False

        # Re-download then manually remove folder from disk without touching DB -> state() detects missing files
        download_all(c, adm)
        import shutil
        shutil.rmtree(app.state.core.downloads.path(w["repo"], w["revision"]))
        st_missing = app.state.core.downloads.state(w["repo"], w["revision"])
        assert st_missing["state"] == "not_downloaded" and st_missing["on_disk"] is False


# ---- S-09: Plugin ID path traversal rejected (DELETE /api/plugins/%2e%2e) ----
def test_s09_plugin_id_traversal_rejected(tmp_path):
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        marker = s.data_dir / "keep_me.txt"
        marker.write_text("safe", encoding="utf-8")

        r = c.delete("/api/plugins/%2e%2e?caches=true", headers=adm)
        assert r.status_code == 400
        assert marker.is_file()

        store = app.state.core.store
        with pytest.raises(APIError) as e1:
            store.remove("..", True, False, "admin")
        assert e1.value.status == 400
        with pytest.raises(APIError) as e2:
            store.rollback("../bad", "1.0.0", "admin")
        assert e2.value.status == 400
        with pytest.raises(APIError) as e3:
            asyncio.run(store.run_smoke(".."))
        assert e3.value.status == 400
        assert marker.is_file()


# ---- S-10: Inventory override validation, malformed recovery, and CardPlan toggle ----
def test_s10_inventory_override_validation_and_recovery(tmp_path):
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        assert c.put("/api/inventory/override", json={"links": [[1]]}, headers=adm).status_code == 400
        assert c.put("/api/inventory/override", json={"links": [[0, 0]]}, headers=adm).status_code == 400
        assert c.put("/api/inventory/override", json={"links": [[0, 99]]}, headers=adm).status_code == 400
        assert c.put("/api/inventory/override", json={"disabled": [99]}, headers=adm).status_code == 400
        # /api/state remains healthy 200
        assert c.get("/api/state", headers=adm).status_code == 200

        # Manually poison DB with malformed override -> apply_override recovers gracefully without 500
        app.state.db.set_meta("inventory_override", json.dumps({"links": [[1], "bad", [0, 1]], "disabled": ["x", 1]}))
        app.state.core.refresh_inventory()
        st = c.get("/api/state", headers=adm)
        assert st.status_code == 200
        assert any("malformed" in w for w in st.json()["inventory"]["warnings"])

    inv = apply_override(fake_inventory(2), "{not-json")
    assert any("malformed" in w for w in inv.warnings)

    # CardPlan.tsx toggleCardDisabled must NOT freeze detected links
    cp_src = (ROOT / "web" / "src" / "pages" / "CardPlan.tsx").read_text(encoding="utf-8")
    idx = cp_src.index("async function toggleCardDisabled")
    snippet = cp_src[idx:idx + 500]
    assert "links: inv.links" not in snippet


# ---- S-11: Downloads cancel kills quantize subprocess & blocks racing delete ----
def test_s11_downloads_cancel_kills_quantize_and_blocks_race(tmp_path):
    s = _make_settings(tmp_path, fake=False)
    app = create_app(s)
    dl = app.state.core.downloads

    # _verify honors cancel_ev
    target = tmp_path / "vtarget"
    target.mkdir()
    (target / "a.bin").write_bytes(b"hello")
    ev = threading.Event()
    ev.set()
    fake_file = SimpleNamespace(rfilename="a.bin", lfs=SimpleNamespace(sha256="0" * 64))
    with pytest.raises(RuntimeError, match="cancelled"):
        dl._verify(target, [fake_file], ev)

    # delete() refuses while background thread event is unset
    k = "org/model@main"
    pending = threading.Event()
    dl._bg_events[k] = pending
    with pytest.raises(APIError) as exc:
        dl.delete("org/model", "main", in_use=False)
    assert exc.value.status == 409
    pending.set()

    # Quantize subprocess is tracked and terminated on cancel()
    async def _run_quant_cancel():
        pl_id = next(iter(app.state.core.registry.plugins.keys()))
        e = {
            "repo": "org/qmodel",
            "revision": "main",
            "plugins": [pl_id],
            "quantize_plugin": pl_id,
            "quantize": {
                "format": "bf4",
                "cache_subdir": "qtest",
                "entry": [sys.executable, "-c", "import time; print('MOATGATE_QUANT_PROGRESS 0.1', flush=True); time.sleep(30)"],
            },
        }
        qk = "org/qmodel@main"
        dl._cancel_events[qk] = threading.Event()
        task = asyncio.create_task(dl._quantize("org/qmodel", "main", e, dl._cancel_events[qk]))
        dl._tasks[qk] = task
        for _ in range(100):
            if qk in dl._procs:
                break
            await asyncio.sleep(0.05)
        assert qk in dl._procs
        proc = dl._procs[qk]
        assert proc.poll() is None
        assert dl.cancel("org/qmodel", "main") is True
        with pytest.raises((asyncio.CancelledError, RuntimeError)):
            await task
        assert proc.poll() is not None

    asyncio.run(_run_quant_cancel())


# ---- S-12: /v1/completions sampling, max_tokens cap, and SSE streaming ----
def test_s12_completions_sampling_and_sse_streaming(tmp_path, monkeypatch):
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        # Enable POST /v1/completions on the fake-chat fixture plugin for this test
        app.state.core.registry.plugins["fake-chat"].manifest.api.append("POST /v1/completions")
        download_all(c, adm)
        apply(c, adm, [CHAT1])

        # Invalid max_tokens rejected by cap_tokens
        r_bad = c.post("/v1/completions", json={"model": "fakechat", "prompt": "hi", "max_tokens": 0}, headers=adm)
        assert r_bad.status_code == 400 and "max_tokens" in r_bad.text

        # Greedy-only sampling enforced by apply_sampling (fakechat temperature=[0, 0], default policy=reject)
        r_bad_t = c.post("/v1/completions", json={"model": "fakechat", "prompt": "hi", "temperature": 0.7}, headers=adm)
        assert r_bad_t.status_code == 400 and "greedy" in r_bad_t.text

        # Streaming SSE proxying (mock runner SSE stream)
        class _FakeStreamResp:
            status_code = 200
            headers = {"content-type": "text/event-stream"}

            async def aiter_lines(self):
                yield 'data: {"id":"cmpl-1","object":"text_completion","choices":[{"text":"hello","index":0}]}'
                yield "data: [DONE]"

            async def aclose(self):
                return None

        gw = app.state.core.gateway
        orig_send = gw.http.send

        async def _fake_send(req, stream=False):
            if stream and str(req.url).endswith("/v1/completions"):
                return _FakeStreamResp()
            return await orig_send(req, stream=stream)

        monkeypatch.setattr(gw.http, "send", _fake_send)
        r_sse = c.post(
            "/v1/completions",
            json={"model": "fakechat", "prompt": "hi", "stream": True},
            headers=adm,
        )
        assert r_sse.status_code == 200, r_sse.text
        assert "text/event-stream" in r_sse.headers.get("content-type", "")
        assert '"text": "hello"' in r_sse.text
        assert "data: [DONE]" in r_sse.text


# ---- S-13: Stale queued/running jobs reconciled to failed on startup ----
def test_s13_jobs_reconcile_interrupted_on_startup(tmp_path):
    s = _make_settings(tmp_path)
    app1 = create_app(s)
    now = time.time()
    app1.state.db.execute(
        "INSERT INTO jobs(id,kind,model,plugin_id,status,progress,detail,request_json,principal,created,updated) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("vid_q1", "video", "m", "p", "queued", 0.0, "queued", "{}", "admin", now, now),
    )
    app1.state.db.execute(
        "INSERT INTO jobs(id,kind,model,plugin_id,status,progress,detail,request_json,principal,created,updated) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("mus_r1", "music", "m", "p", "running", 0.5, "running", "{}", "admin", now, now),
    )
    app1.state.db.execute(
        "INSERT INTO jobs(id,kind,model,plugin_id,status,progress,detail,request_json,principal,created,updated,finished) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        ("vid_ok", "video", "m", "p", "completed", 1.0, "completed", "{}", "admin", now, now, now),
    )

    # Fresh app startup runs Core.start() -> reconcile_interrupted()
    app2 = create_app(s)
    with TestClient(app2) as c:
        adm = _admin_headers(c)
        j1 = app2.state.core.jobs.get("vid_q1")
        j2 = app2.state.core.jobs.get("mus_r1")
        j3 = app2.state.core.jobs.get("vid_ok")
        assert j1["status"] == "failed" and "interrupted" in (j1["error"] or "") and j1["finished"] is not None
        assert j2["status"] == "failed" and "interrupted" in (j2["error"] or "") and j2["finished"] is not None
        assert j3["status"] == "completed"


# ---- S-14: Non-admin /api/voices read + SSE reconnect fallback in UI ----
def test_s14_voices_non_admin_read_and_ui_sse_reconnect(tmp_path):
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        assert c.post("/api/users", json={"username": "ttsuser", "password": "ttsuser-pass", "role": "user"},
                      headers=adm).status_code == 201
    with TestClient(app) as u_client:
        csrf = _login(u_client, "ttsuser", "ttsuser-pass")
        r = u_client.get("/api/voices")
        assert r.status_code == 200 and r.json() == {"data": []}
        # Upload still admin-only
        r_up = u_client.post(
            "/api/voices",
            files={"file": ("v.wav", b"RIFF0000WAVE", "audio/wav")},
            data={"transcript": "hi", "name": "v", "consent": "true"},
            headers=csrf,
        )
        assert r_up.status_code == 403

    sw_src = (ROOT / "web" / "src" / "pages" / "Switching.tsx").read_text(encoding="utf-8")
    logs_src = (ROOT / "web" / "src" / "pages" / "Logs.tsx").read_text(encoding="utf-8")
    assert "reconnectTimer" in sw_src and "startPolling" in sw_src
    assert "reconnectTimer" in logs_src


# ---- S-15: IndexClient verifies cached .json + .minisig on startup ----
def test_s15_index_cache_verifies_minisign_on_startup(tmp_path):
    pub_s, sec_s = generate_test_keypair()
    pub = load_public_key(pub_s)
    src_dir = tmp_path / "idx_src"
    src_dir.mkdir()
    raw = json.dumps({"schema": 1, "plugins": [{"id": "legit-plugin"}], "boards": {}, "releases": []}).encode("utf-8")
    (src_dir / "index.json").write_bytes(raw)
    (src_dir / "index.json.minisig").write_text(sign(raw, sec_s, "moatgate-index 2026-12-18 file:index.json"))

    cache_dir = tmp_path / "idx_cache"
    c1 = IndexClient(cache_dir, [IndexSource("official", str(src_dir), [pub], True)])
    c1.refresh()
    assert (cache_dir / "official.json").is_file()
    assert (cache_dir / "official.json.minisig").is_file()

    # Clean restart loads verified cached index
    c2 = IndexClient(cache_dir, [IndexSource("official", str(tmp_path / "offline"), [pub], True)])
    assert [e["id"] for e in c2.entries()] == ["legit-plugin"]

    # Tampered cache JSON is discarded on startup
    (cache_dir / "official.json").write_bytes(raw.replace(b"legit-plugin", b"evil-plugin!"))
    c3 = IndexClient(cache_dir, [IndexSource("official", str(tmp_path / "offline"), [pub], True)])
    assert c3.entries() == []

    # Unsigned cache (missing .minisig) is discarded on startup
    (cache_dir / "official.json").write_bytes(raw)
    (cache_dir / "official.json.minisig").unlink()
    c4 = IndexClient(cache_dir, [IndexSource("official", str(tmp_path / "offline"), [pub], True)])
    assert c4.entries() == []


# ---- S-16: detect_inventory runs off the event loop via asyncio.to_thread ----
def test_s16_inventory_async_does_not_block_event_loop(tmp_path, monkeypatch):
    from moatgate import core as core_mod

    def _slow_detect(card_links=None):
        time.sleep(0.25)
        return fake_inventory(2)

    monkeypatch.setattr(core_mod, "detect_inventory", _slow_detect)
    s = _make_settings(tmp_path, fake=False)
    app = create_app(s)
    c = app.state.core

    async def _measure():
        ticks = 0

        async def _ticker():
            nonlocal ticks
            for _ in range(10):
                await asyncio.sleep(0.02)
                ticks += 1

        t_task = asyncio.create_task(_ticker())
        inv = await c.refresh_inventory_async()
        await t_task
        return inv, ticks

    inv, ticks = asyncio.run(_measure())
    assert len(inv.cards) == 2
    assert ticks == 10


# ---- S2-01: Helper periodic heartbeat (loop mode), mode='oneshot', and systemd heartbeat timer ----
def test_s2_01_helper_heartbeat_modes_and_systemd_timer(tmp_path, monkeypatch):
    helper_p = ROOT / "deploy" / "helper" / "moatgate-helper.sh"
    install_p = ROOT / "deploy" / "install.sh"
    hb_svc = ROOT / "deploy" / "helper" / "moatgate-helper-heartbeat.service"
    hb_tmr = ROOT / "deploy" / "helper" / "moatgate-helper-heartbeat.timer"
    assert hb_svc.is_file() and hb_tmr.is_file()
    for p in (hb_svc, hb_tmr):
        assert b"\r" not in p.read_bytes(), f"{p.name} must have pure LF"
    assert "--heartbeat-only" in hb_svc.read_text(encoding="utf-8")
    assert "OnUnitActiveSec=" in hb_tmr.read_text(encoding="utf-8")
    install_txt = install_p.read_text(encoding="utf-8")
    assert "moatgate-helper-heartbeat.service" in install_txt
    assert "moatgate-helper-heartbeat.timer" in install_txt

    # Updater.helper() allows mode='oneshot' up to 150s (5x the 30s heartbeat timer) while rejecting
    # stale oneshot (> 150s) and stale loop/fake/legacy (> 60s).
    monkeypatch.setenv("MOATGATE_FAKE_HELPER", "0")
    s = _make_settings(tmp_path)
    app = create_app(s)
    upd = app.state.core.updater
    hf = s.control_dir / "helper.json"

    hf.write_text(json.dumps({"engine": "podman", "version": "1", "mode": "oneshot", "heartbeat": time.time() - 90.0}))
    got_oneshot = upd.helper()
    assert got_oneshot is not None and got_oneshot["mode"] == "oneshot"

    hf.write_text(json.dumps({"engine": "podman", "version": "1", "mode": "oneshot", "heartbeat": time.time() - 200.0}))
    assert upd.helper() is None

    for stale_mode in ("loop", "fake", None):
        payload = {"engine": "podman", "version": "1", "heartbeat": time.time() - 120.0}
        if stale_mode is not None:
            payload["mode"] = stale_mode
        hf.write_text(json.dumps(payload))
        assert upd.helper() is None

    bash = _find_bash()
    if bash:
        # --once --heartbeat-only emits mode='oneshot'
        data1 = tmp_path / "h1"
        (data1 / "control").mkdir(parents=True)
        r1 = subprocess.run(
            [bash, helper_p.as_posix(), "--engine", "fake", "--data", data1.as_posix(), "--once", "--heartbeat-only"],
            capture_output=True, text=True, timeout=30,
        )
        assert r1.returncode == 0, r1.stderr
        h1 = json.loads((data1 / "control" / "helper.json").read_text(encoding="utf-8"))
        assert h1["mode"] == "oneshot" and isinstance(h1["heartbeat"], (int, float))

        # Loop mode emits mode='loop' and refreshes heartbeat periodically even while idle
        data2 = tmp_path / "h2"
        (data2 / "control").mkdir(parents=True)
        env = dict(os.environ, MOATGATE_HELPER_HEARTBEAT_S="1", MOATGATE_HELPER_POLL_S="1")
        proc = subprocess.Popen(
            [bash, helper_p.as_posix(), "--engine", "fake", "--data", data2.as_posix()],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        try:
            hf2 = data2 / "control" / "helper.json"
            first_hb = None
            for _ in range(80):
                if hf2.is_file():
                    try:
                        d = json.loads(hf2.read_text(encoding="utf-8"))
                        if d.get("mode") == "loop":
                            first_hb = float(d["heartbeat"])
                            break
                    except ValueError:
                        pass
                time.sleep(0.1)
            assert first_hb is not None, "loop helper did not write initial helper.json"

            advanced = False
            for _ in range(80):
                time.sleep(0.1)
                try:
                    d2 = json.loads(hf2.read_text(encoding="utf-8"))
                    if float(d2["heartbeat"]) > first_hb:
                        advanced = True
                        break
                except (OSError, ValueError):
                    pass
            assert advanced, "loop helper did not refresh heartbeat while idle"
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


# ---- S2-02: Updater never unlinks root-owned update-result in sticky 1775 control/; matches by id ----
def test_s2_02_updater_no_unlink_on_sticky_control_and_id_matching(tmp_path, monkeypatch):
    updater_src = (ROOT / "src" / "moatgate" / "store" / "updater.py").read_text(encoding="utf-8")
    assert "self.res.unlink" not in updater_src

    monkeypatch.setenv("MOATGATE_FAKE_HELPER", "0")
    s = _make_settings(tmp_path)
    app = create_app(s)

    # Pre-populate a stale root-owned update-result and forbid unlinking it (simulating sticky 1775 EPERM)
    res_file = s.control_dir / "update-result"
    res_file.write_text(json.dumps({"id": "old-req-1", "status": "updated", "version": "0.1.9"}), encoding="utf-8")
    (s.control_dir / "helper.json").write_text(
        json.dumps({"engine": "podman", "version": "1", "mode": "oneshot", "heartbeat": time.time()}),
        encoding="utf-8",
    )

    orig_unlink = Path.unlink

    def _guarded_unlink(self, *args, **kwargs):
        if self.name == "update-result":
            raise PermissionError("Operation not permitted (sticky 1775 root-owned update-result)")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _guarded_unlink)

    with TestClient(app) as c:
        adm = _admin_headers(c)
        assert c.post("/api/store/refresh", headers=adm).status_code == 200
        req_r = c.post("/api/updates/apply", json={"version": "0.2.0", "reapply_plan": False}, headers=adm)
        assert req_r.status_code == 202, req_r.text
        rid = req_r.json()["id"]

        req_file = s.control_dir / "update-request"
        for _ in range(100):
            if req_file.is_file():
                break
            time.sleep(0.05)
        assert req_file.is_file(), "updater failed before writing update-request (possible EPERM)"
        # Updater must NOT have accepted the stale old-req-1 result
        assert c.get("/api/updates", headers=adm).json()["state"]["phase"] == "waiting_for_helper"

        # Now host helper replaces update-result with matching id
        res_file.write_text(
            json.dumps({"id": rid, "status": "updated", "version": "0.2.0", "detail": "ok"}),
            encoding="utf-8",
        )
        for _ in range(100):
            st = c.get("/api/updates", headers=adm).json()["state"]
            if st["phase"] == "done":
                break
            time.sleep(0.05)
        assert st["phase"] == "done" and st["result"]["id"] == rid


# ---- S2-03: Label-owned API keys work; disabled user keys rejected; deleted user keys revoked ----
def test_s2_03_label_owned_api_keys_allowed_disabled_user_keys_rejected(tmp_path):
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        # Non-user free-text label owners (admin & non-admin) must work
        r_ci = c.post("/api/keys", json={"name": "ci-key", "owner": "ci-bot", "scopes": {"admin": True}}, headers=adm)
        assert r_ci.status_code == 201, r_ci.text
        ci_h = {"Authorization": f"Bearer {r_ci.json()['key']}"}
        assert c.get("/v1/models", headers=ci_h).status_code == 200
        assert c.get("/api/auth/me", headers=ci_h).status_code == 200

        r_lap = c.post("/api/keys", json={"name": "laptop-key", "owner": "laptop", "scopes": {"admin": False}}, headers=adm)
        assert r_lap.status_code == 201, r_lap.text
        lap_h = {"Authorization": f"Bearer {r_lap.json()['key']}"}
        assert c.get("/v1/models", headers=lap_h).status_code == 200

        # Real user key: rejected when disabled, restored when re-enabled, revoked when user deleted
        assert c.post("/api/users", json={"username": "dave", "password": "dave-password", "role": "user"},
                      headers=adm).status_code == 201
        dk = c.post("/api/keys", json={"name": "dave-key", "owner": "dave", "scopes": {"admin": False}},
                    headers=adm).json()["key"]
        dh = {"Authorization": f"Bearer {dk}"}
        assert c.get("/v1/models", headers=dh).status_code == 200
        assert c.patch("/api/users/dave", json={"disabled": True}, headers=adm).status_code == 200
        assert c.get("/v1/models", headers=dh).status_code == 401
        assert c.patch("/api/users/dave", json={"disabled": False}, headers=adm).status_code == 200
        assert c.get("/v1/models", headers=dh).status_code == 200
        assert c.delete("/api/users/dave", headers=adm).status_code == 200
        assert c.get("/v1/models", headers=dh).status_code == 401


# ---- S2-04: MOATGATE_TRUSTED_PROXIES shipped in deploy files + one-time untrusted XFF warning ----
def test_s2_04_trusted_proxies_deploy_defaults_and_untrusted_xff_warning(tmp_path, caplog):
    compose_txt = (ROOT / "deploy" / "docker" / "compose.yaml").read_text(encoding="utf-8")
    env_ex_txt = (ROOT / "deploy" / "docker" / ".env.example").read_text(encoding="utf-8")
    quadlet_txt = (ROOT / "deploy" / "podman" / "moatgate.container").read_text(encoding="utf-8")
    install_txt = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")

    for txt in (compose_txt, env_ex_txt, quadlet_txt, install_txt):
        assert "MOATGATE_TRUSTED_PROXIES" in txt
        assert "172.16.0.0/12" in txt
    assert "10.88.0.0/16" in quadlet_txt

    s = _make_settings(tmp_path, trusted_proxies="127.0.0.1")
    app = create_app(s)
    caplog.set_level("WARNING", logger="moatgate.session")
    with TestClient(app, client=("198.51.100.9", 51000)) as untrusted_c:
        for _ in range(2):
            r = untrusted_c.post(
                "/api/auth/login",
                json={"username": "admin", "password": ADMIN_PW},
                headers={"X-Forwarded-For": "203.0.113.55", "X-Forwarded-Proto": "https"},
            )
            assert r.status_code == 200
            assert "Secure" not in r.headers.get("set-cookie", "")

    xff_warnings = [rec for rec in caplog.records if "MOATGATE_TRUSTED_PROXIES" in rec.getMessage()]
    assert len(xff_warnings) == 1
    assert "198.51.100.9" in xff_warnings[0].getMessage()

    # With Docker bridge CIDR trusted, 172.17.0.1 produces zero warnings and honors X-Forwarded-Proto
    caplog.clear()
    s2 = _make_settings(tmp_path / "d2", trusted_proxies="127.0.0.1,::1,172.16.0.0/12")
    app2 = create_app(s2)
    with TestClient(app2, client=("172.17.0.1", 51001)) as bridge_c:
        r2 = bridge_c.post(
            "/api/auth/login",
            json={"username": "admin", "password": ADMIN_PW},
            headers={"X-Forwarded-For": "203.0.113.55", "X-Forwarded-Proto": "https"},
        )
        assert r2.status_code == 200
        assert "Secure" in r2.headers.get("set-cookie", "")
    assert not [rec for rec in caplog.records if "MOATGATE_TRUSTED_PROXIES" in rec.getMessage()]


# ---- S2-05: Symlinked update-request is logged, unlinked (not followed), and exits 0 ----
def test_s2_05_helper_unlinks_symlinked_update_request_and_exits_cleanly(tmp_path):
    helper_p = ROOT / "deploy" / "helper" / "moatgate-helper.sh"
    helper_txt = helper_p.read_text(encoding="utf-8")
    assert 'if [ -L "$REQ" ]; then' in helper_txt
    assert 'rm -f "$REQ"' in helper_txt

    bash = _find_bash()
    if not bash:
        return
    data = tmp_path / "data"
    (data / "control").mkdir(parents=True)
    victim = tmp_path / "victim-target.txt"
    victim.write_text("DO_NOT_DELETE_OR_READ", encoding="utf-8")
    req_link = data / "control" / "update-request"
    try:
        os.symlink(victim, req_link)
    except OSError:
        return  # Windows without developer-mode symlink privilege

    run = subprocess.run(
        [bash, helper_p.as_posix(), "--engine", "fake", "--data", data.as_posix(), "--once"],
        capture_output=True, text=True, timeout=30,
    )
    assert run.returncode == 0, run.stderr
    assert "SECURITY WARNING" in run.stderr
    assert not req_link.exists() and not req_link.is_symlink()
    assert victim.is_file() and victim.read_text(encoding="utf-8") == "DO_NOT_DELETE_OR_READ"


# ---- S2-06: POST /api/auth/password throttles current_password brute-force ----
def test_s2_06_change_password_throttles_current_password_bruteforce(tmp_path, monkeypatch):
    monkeypatch.setenv("MOATGATE_LOGIN_MAX_ATTEMPTS", "3")
    s = _make_settings(tmp_path)
    app = create_app(s)
    with TestClient(app) as c:
        adm = _admin_headers(c)
        assert c.post("/api/users", json={"username": "eve", "password": "eve-password-1", "role": "user"},
                      headers=adm).status_code == 201

    with TestClient(app) as c_adm, TestClient(app) as c_eve:
        csrf_adm = _login(c_adm, "admin", ADMIN_PW)
        for _ in range(3):
            r = c_adm.post(
                "/api/auth/password",
                json={"current_password": "wrong-pw", "password": "new-password-123"},
                headers=csrf_adm,
            )
            assert r.status_code == 401
        r_429 = c_adm.post(
            "/api/auth/password",
            json={"current_password": ADMIN_PW, "password": "new-password-123"},
            headers=csrf_adm,
        )
        assert r_429.status_code == 429
        assert "retry-after" in {k.lower() for k in r_429.headers.keys()}

        # Valid change before throttle limit succeeds and clears the failure counter
        csrf_eve = _login(c_eve, "eve", "eve-password-1")
        for _ in range(2):
            assert c_eve.post(
                "/api/auth/password",
                json={"current_password": "wrong-pw", "password": "eve-password-2"},
                headers=csrf_eve,
            ).status_code == 401
        assert c_eve.post(
            "/api/auth/password",
            json={"current_password": "eve-password-1", "password": "eve-password-2"},
            headers=csrf_eve,
        ).status_code == 200
        # After clearing, eve can log in with the new password and again has a clean throttle budget
        csrf_eve2 = _login(c_eve, "eve", "eve-password-2")
        assert c_eve.post(
            "/api/auth/password",
            json={"current_password": "wrong-pw", "password": "eve-password-3"},
            headers=csrf_eve2,
        ).status_code == 401


# ---- S3-01: Oneshot helper heartbeat enforces env-overridable max age (default 150s) ----
def test_s3_01_oneshot_helper_max_age_and_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("MOATGATE_FAKE_HELPER", "0")
    monkeypatch.delenv("MOATGATE_HELPER_ONESHOT_MAX_AGE_S", raising=False)
    monkeypatch.delenv("MOATGATE_HELPER_MAX_AGE_S", raising=False)
    s = _make_settings(tmp_path)
    app = create_app(s)
    upd = app.state.core.updater
    hf = s.control_dir / "helper.json"

    # Within default 150s window (e.g. 100s old) -> accepted for oneshot, rejected for loop/fake/legacy
    hf.write_text(json.dumps({"engine": "podman", "version": "1", "mode": "oneshot", "heartbeat": time.time() - 100.0}))
    assert upd.helper() is not None and upd.helper()["mode"] == "oneshot"

    # Beyond default 150s window (e.g. 160s old) -> rejected for oneshot, and /api/updates/apply refuses with 409
    hf.write_text(json.dumps({"engine": "podman", "version": "1", "mode": "oneshot", "heartbeat": time.time() - 160.0}))
    assert upd.helper() is None
    with TestClient(app) as c:
        adm = _admin_headers(c)
        assert c.post("/api/store/refresh", headers=adm).status_code == 200
        assert c.post("/api/updates/apply", json={"version": "0.2.0"}, headers=adm).status_code == 409

    # Env override MOATGATE_HELPER_ONESHOT_MAX_AGE_S raises oneshot window without relaxing loop/fake/legacy
    monkeypatch.setenv("MOATGATE_HELPER_ONESHOT_MAX_AGE_S", "300")
    hf.write_text(json.dumps({"engine": "podman", "version": "1", "mode": "oneshot", "heartbeat": time.time() - 200.0}))
    assert upd.helper() is not None
    hf.write_text(json.dumps({"engine": "podman", "version": "1", "mode": "oneshot", "heartbeat": time.time() - 350.0}))
    assert upd.helper() is None

    for cont_mode in ("loop", "fake", None):
        payload = {"engine": "podman", "version": "1", "heartbeat": time.time() - 90.0}
        if cont_mode is not None:
            payload["mode"] = cont_mode
        hf.write_text(json.dumps(payload))
        assert upd.helper() is None


# ---- S3-02: Helper survives malformed update-request JSON and unlinks symlink targets ----
def test_s3_02_helper_survives_malformed_json_and_unlinks_symlink_targets(tmp_path):
    helper_p = ROOT / "deploy" / "helper" / "moatgate-helper.sh"
    helper_txt = helper_p.read_text(encoding="utf-8")
    assert b"\r" not in helper_p.read_bytes()
    assert "if ! handle; then" in helper_txt
    assert "unlink_if_symlink" in helper_txt
    assert "refusing symlink target" not in helper_txt

    bash = _find_bash()
    if not bash:
        return

    # (a-1) --once mode with malformed JSON & non-object JSON: removes corrupt file, refreshes heartbeat, exits 0
    for bad_body in ("{not-valid-json", "[1, 2, 3]"):
        data1 = tmp_path / ("bad_" + str(abs(hash(bad_body))))
        (data1 / "control").mkdir(parents=True)
        req_f = data1 / "control" / "update-request"
        req_f.write_text(bad_body, encoding="utf-8")
        r = subprocess.run(
            [bash, helper_p.as_posix(), "--engine", "fake", "--data", data1.as_posix(), "--once"],
            capture_output=True, text=True, timeout=30,
        )
        assert r.returncode == 0, r.stderr
        assert "handle failed" in r.stderr
        assert not req_f.exists()
        hb = json.loads((data1 / "control" / "helper.json").read_text(encoding="utf-8"))
        assert hb["mode"] == "oneshot" and isinstance(hb["heartbeat"], (int, float))

    # (a-2) Loop mode survives malformed update-request JSON, keeps heartbeating, and handles next valid request
    data2 = tmp_path / "loop_survive"
    (data2 / "control").mkdir(parents=True)
    (data2 / "db").mkdir()
    backup = data2 / "backups" / "20261218-000002"
    backup.mkdir(parents=True)
    sqlite3.connect(backup / "moatgate.sqlite").close()
    env = dict(os.environ, MOATGATE_HELPER_HEARTBEAT_S="1", MOATGATE_HELPER_POLL_S="1")
    proc = subprocess.Popen(
        [bash, helper_p.as_posix(), "--engine", "fake", "--data", data2.as_posix()],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    try:
        hf2 = data2 / "control" / "helper.json"
        for _ in range(80):
            if hf2.is_file():
                break
            time.sleep(0.1)
        assert hf2.is_file()

        # Drop corrupt JSON into update-request
        req2 = data2 / "control" / "update-request"
        req2.write_text("{corrupt json!!!", encoding="utf-8")
        for _ in range(80):
            if not req2.exists():
                break
            time.sleep(0.1)
        assert not req2.exists(), "loop helper did not consume/remove malformed update-request"
        assert proc.poll() is None, "loop helper died on malformed update-request JSON"

        # Now drop a valid request and verify the still-alive loop helper processes it cleanly
        valid_req = {
            "id": "s3-02-ok",
            "action": "update",
            "version": "0.2.0",
            "digest": "sha256:" + "c" * 64,
            "backup": backup.as_posix(),
        }
        req2.write_text(json.dumps(valid_req), encoding="utf-8")
        res2 = data2 / "control" / "update-result"
        for _ in range(100):
            if res2.is_file():
                try:
                    d = json.loads(res2.read_text(encoding="utf-8"))
                    if d.get("id") == "s3-02-ok" and d.get("status") == "updated":
                        break
                except ValueError:
                    pass
            time.sleep(0.1)
        assert proc.poll() is None
        assert json.loads(res2.read_text(encoding="utf-8"))["status"] == "updated"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    # (b) Symlinked helper.json AND update-result are warned, unlinked, and replaced without touching targets
    data3 = tmp_path / "sym_targets"
    (data3 / "control").mkdir(parents=True)
    (data3 / "db").mkdir()
    backup3 = data3 / "backups" / "20261218-000003"
    backup3.mkdir(parents=True)
    sqlite3.connect(backup3 / "moatgate.sqlite").close()
    v_hb = tmp_path / "victim_hb.txt"
    v_res = tmp_path / "victim_res.txt"
    v_hb.write_text("KEEP_HB", encoding="utf-8")
    v_res.write_text("KEEP_RES", encoding="utf-8")
    hb_link = data3 / "control" / "helper.json"
    res_link = data3 / "control" / "update-result"
    try:
        os.symlink(v_hb, hb_link)
        os.symlink(v_res, res_link)
    except OSError:
        return  # Windows without developer-mode symlink privilege
    req3 = {
        "id": "s3-02-sym",
        "action": "update",
        "version": "0.2.0",
        "digest": "sha256:" + "d" * 64,
        "backup": backup3.as_posix(),
    }
    (data3 / "control" / "update-request").write_text(json.dumps(req3), encoding="utf-8")
    r3 = subprocess.run(
        [bash, helper_p.as_posix(), "--engine", "fake", "--data", data3.as_posix(), "--once"],
        capture_output=True, text=True, timeout=60,
    )
    assert r3.returncode == 0, r3.stderr
    assert "SECURITY WARNING" in r3.stderr
    assert not hb_link.is_symlink() and hb_link.is_file()
    assert not res_link.is_symlink() and res_link.is_file()
    assert json.loads(res_link.read_text(encoding="utf-8"))["status"] == "updated"
    assert json.loads(hb_link.read_text(encoding="utf-8"))["mode"] == "oneshot"
    assert v_hb.read_text(encoding="utf-8") == "KEEP_HB"
    assert v_res.read_text(encoding="utf-8") == "KEEP_RES"


# ---- S3 minor: No spurious XFF warning when uvicorn ProxyHeadersMiddleware already honored XFF/XFP ----
def test_s3_minor_uvicorn_proxy_headers_no_spurious_xff_warning(tmp_path, caplog):
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    s = _make_settings(tmp_path, trusted_proxies="127.0.0.1,::1,172.16.0.0/12")
    raw_app = create_app(s)
    wrapped_app = ProxyHeadersMiddleware(raw_app, trusted_hosts=s.trusted_proxies)
    caplog.set_level("WARNING", logger="moatgate.session")

    # Trusted proxy 172.17.0.1 -> uvicorn rewrites client.host to 203.0.113.77 and scheme to https
    with TestClient(wrapped_app, client=("172.17.0.1", 52000)) as proxy_c:
        r1 = proxy_c.post(
            "/api/auth/login",
            json={"username": "admin", "password": ADMIN_PW},
            headers={"X-Forwarded-For": "203.0.113.77", "X-Forwarded-Proto": "https"},
        )
        assert r1.status_code == 200
        assert "Secure" in r1.headers.get("set-cookie", "")

        # Multi-hop XFF where proxy appends real client IP -> uvicorn picks 203.0.113.88
        r2 = proxy_c.post(
            "/api/auth/login",
            json={"username": "admin", "password": ADMIN_PW},
            headers={"X-Forwarded-For": "198.51.100.1, 203.0.113.88", "X-Forwarded-Proto": "https"},
        )
        assert r2.status_code == 200
        assert "Secure" in r2.headers.get("set-cookie", "")

        # Plain HTTP proxy -> uvicorn rewrites client.host and keeps scheme http
        r3 = proxy_c.post(
            "/api/auth/login",
            json={"username": "admin", "password": ADMIN_PW},
            headers={"X-Forwarded-For": "203.0.113.77", "X-Forwarded-Proto": "http"},
        )
        assert r3.status_code == 200
        assert "Secure" not in r3.headers.get("set-cookie", "")

    assert not [rec for rec in caplog.records if "MOATGATE_TRUSTED_PROXIES" in rec.getMessage()]

    # Genuine untrusted peer spoofing XFF/XFP STILL emits the one-time warning
    with TestClient(wrapped_app, client=("198.51.100.9", 52001)) as untrusted_c:
        r4 = untrusted_c.post(
            "/api/auth/login",
            json={"username": "admin", "password": ADMIN_PW},
            headers={"X-Forwarded-For": "203.0.113.77", "X-Forwarded-Proto": "https"},
        )
        assert r4.status_code == 200
        assert "Secure" not in r4.headers.get("set-cookie", "")

    xff_warnings = [rec for rec in caplog.records if "MOATGATE_TRUSTED_PROXIES" in rec.getMessage()]
    assert len(xff_warnings) == 1
    assert "198.51.100.9" in xff_warnings[0].getMessage()

    # Direct client spoofing its OWN IP in XFF alongside X-Forwarded-Proto: https over HTTP STILL warns
    caplog.clear()
    raw_app2 = create_app(_make_settings(tmp_path / "p2", trusted_proxies="127.0.0.1"))
    wrapped_app2 = ProxyHeadersMiddleware(raw_app2, trusted_hosts="127.0.0.1")
    with TestClient(wrapped_app2, client=("203.0.113.77", 52002)) as spoof_c:
        r5 = spoof_c.post(
            "/api/auth/login",
            json={"username": "admin", "password": ADMIN_PW},
            headers={"X-Forwarded-For": "203.0.113.77", "X-Forwarded-Proto": "https"},
        )
        assert r5.status_code == 200
        assert "Secure" not in r5.headers.get("set-cookie", "")
    assert len([rec for rec in caplog.records if "MOATGATE_TRUSTED_PROXIES" in rec.getMessage()]) == 1
