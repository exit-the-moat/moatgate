import json
import subprocess
import time
from pathlib import Path

import pytest

from moatgate.minisign import MinisignError, generate_test_keypair, load_public_key, sign, verify
from moatgate.store.fetch import FetchError, fetch_git, tree_hash_dir, tree_hash_git

from conftest import FIXTURES
from helpers import CHAT1, apply, download_all


def test_minisign_roundtrip_and_tamper():
    pub, sec = generate_test_keypair()
    k = load_public_key(pub)
    sig = sign(b"hello", sec, "timestamp:1")
    assert verify(b"hello", sig, [k]) == "timestamp:1"
    with pytest.raises(MinisignError):
        verify(b"hellO", sig, [k])
    other = load_public_key(generate_test_keypair()[0])
    with pytest.raises(MinisignError, match="unknown key"):
        verify(b"hello", sig, [other])
    lines = sig.splitlines()
    lines[2] = "trusted comment: timestamp:2"  # tampered trusted comment -> global signature fails
    with pytest.raises(MinisignError):
        verify(b"hello", "\n".join(lines), [k])
    legacy = sign(b"x", sec, prehash=False)  # legacy 'Ed' signatures verify too
    assert verify(b"x", legacy, [k])


def test_git_fetch_and_tree_hash(tmp_path):
    src = tmp_path / "repo"
    src.mkdir()
    (src / "moatgate.yaml").write_bytes(b"id: x\n")  # bytes: no CRLF conversion on Windows
    (src / "a.txt").write_bytes(b"a\n")
    g = lambda *a: subprocess.run(["git", *a], cwd=src, check=True, capture_output=True)  # noqa: E731
    g("init", "-q")
    g("-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", ".")
    g("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "x")
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, capture_output=True, text=True).stdout.strip()
    th = tree_hash_git(src, commit)
    assert th == tree_hash_dir(src)  # same definition for a folder and a commit
    f = fetch_git(str(src), commit, tmp_path / "out", th)
    assert f.verified and (f.path / "a.txt").read_text() == "a\n"
    with pytest.raises(FetchError, match="tree hash mismatch"):
        fetch_git(str(src), commit, tmp_path / "out2", "0" * 64)


def test_store_browse_fit_review_install(client, admin):
    r = client.post("/api/store/refresh", headers=admin).json()
    assert r["official"]["error"] is None and r["official"]["plugins"] == 2
    data = client.get("/api/store", headers=admin).json()["data"]
    by = {d["id"]: d for d in data}
    assert by["fake-echo"]["fit"]["status"] == "fits_now" and by["fake-echo"]["latest"]["version"] == "1.1.0"
    big = by["big-moe"]["fit"]
    assert big["status"] == "no" and any("needs 4 cards" in r for r in big["topologies"][0]["reasons"])
    fits = client.get("/api/store?fits_only=true", headers=admin).json()["data"]
    assert [d["id"] for d in fits] == ["fake-echo"]
    m = client.get("/api/store/matrix", headers=admin).json()["data"]
    assert {row["id"] for row in m} == {"fake-echo", "big-moe"}
    rv = client.get("/api/store/fake-echo/review", headers=admin).json()
    assert rv["build_sh"].startswith("#!/bin/sh") and "1.1.0" in rv["changelog"]
    assert rv["trust"] == "community" and "trusting its authors" in rv["trust_note"]
    assert any("NOT verified" in n for n in rv["notes"])  # fake mode copy, said plainly
    assert client.post("/api/store/fake-echo/install", json={}, headers=admin).status_code == 400
    r = client.post("/api/store/fake-echo/install", json={"approve": True}, headers=admin).json()
    assert r["active"] and r["selftest"]["ok"], r
    pl = {p["id"]: p for p in client.get("/api/plugins", headers=admin).json()["data"]}
    assert pl["fake-echo"]["source"] == "installed" and pl["fake-echo"]["trust"] == "community"
    assert client.get("/api/store/fake-echo/review?version=1.0.0", headers=admin).status_code == 400  # yanked
    # the installed plugin can serve
    s = apply(client, admin, [{"plugin": "fake-echo", "topology": "cpu", "cards": []}])
    assert s["state"] == "done"
    assert client.delete("/api/plugins/fake-echo", headers=admin).status_code == 409  # in the active plan
    apply(client, admin, [])
    r = client.delete("/api/plugins/fake-echo?caches=true", headers=admin).json()
    assert r["code"] is True
    assert "fake-echo" not in {p["id"] for p in client.get("/api/plugins", headers=admin).json()["data"]}


def test_index_signature_refused(client, admin, tmp_path):
    bad = tmp_path / "idx"
    bad.mkdir()
    raw = (FIXTURES / "index" / "index.json").read_bytes()
    (bad / "index.json").write_bytes(raw.replace(b"fake-echo", b"evil-echo"))
    (bad / "index.json.minisig").write_text((FIXTURES / "index" / "index.json.minisig").read_text())
    st = client.app.state.core.store
    st.index.sources[0].url = str(bad)
    r = st.refresh()
    assert "does not verify" in r["official"]["error"]


def test_updater_flow_with_fake_helper(client, admin):
    client.post("/api/store/refresh", headers=admin)
    download_all(client, admin)
    apply(client, admin, [CHAT1])
    u = client.get("/api/updates", headers=admin).json()
    assert u["helper"]["engine"] == "fake"
    assert [r["version"] for r in u["available"]] == ["0.2.1-bad", "0.2.0"]
    bad = u["available"][0]
    assert bad["impact"]["incompatible_plugins"] == []
    assert u["manual_commands"]["docker"]
    r = client.post("/api/updates/apply", json={"version": "0.2.1-bad", "reapply_plan": False}, headers=admin)
    assert r.status_code == 202
    for _ in range(200):
        st = client.get("/api/updates", headers=admin).json()["state"]
        if st["phase"] in ("done", "failed"):
            break
        time.sleep(0.05)
    assert st["result"]["status"] == "rolled_back"
    assert Path(st["backup"], "moatgate.sqlite").is_file()
    assert client.get("/api/instances", headers=admin).json()["data"] == []  # drained + stopped cleanly first
    r = client.post("/api/updates/apply", json={"version": "0.2.0", "reapply_plan": True}, headers=admin)
    for _ in range(400):
        st = client.get("/api/updates", headers=admin).json()["state"]
        if st["phase"] in ("done", "failed"):
            break
        time.sleep(0.05)
    assert st["result"]["status"] == "updated"
    assert client.get("/api/health").json()["version"] == "0.2.0"
    assert client.post("/api/updates/apply", json={"version": "9.9.9"}, headers=admin).status_code == 404


def test_voices_need_consent(client, admin):
    from moatgate_runner.fakes import sine_wav
    wav = sine_wav(0.2)
    r = client.post("/api/voices", files={"file": ("v.wav", wav, "audio/wav")},
                    data={"transcript": "hello", "name": "Test Voice"}, headers=admin)
    assert r.status_code == 400
    r = client.post("/api/voices", files={"file": ("v.wav", wav, "audio/wav")},
                    data={"transcript": "hello", "name": "Test Voice", "consent": "true"}, headers=admin)
    assert r.status_code == 201
    assert len(client.get("/api/voices", headers=admin).json()["data"]) == 1


def test_real_keypair_format_and_shipped_key():
    from moatgate.minisign import generate_keypair
    from moatgate.store.index import load_keys
    pub, sec = generate_keypair("t")
    assert sec.startswith("untrusted comment: minisign secret key")
    k = load_public_key(pub)
    assert verify(b"data", sign(b"data", sec, "tc"), [k]) == "tc"
    shipped = [x.key_id_hex for x in load_keys([])]
    assert "B36BBD3104EF4DD4" in shipped


def test_encrypted_secret_key_roundtrip():
    from moatgate.minisign import (MinisignError, encrypt_secret, generate_keypair, is_encrypted,
                                     public_key_of)
    pub, sec = generate_keypair("t")
    enc = encrypt_secret(sec, "correct horse", opslimit=524288, memlimit=16777216)  # fast params for the test
    assert is_encrypted(enc) and enc.startswith("untrusted comment: minisign encrypted secret key")
    k = load_public_key(pub)
    assert public_key_of(enc, "correct horse").key_id == k.key_id
    assert verify(b"d", sign(b"d", enc, "tc", password=lambda: "correct horse"), [k]) == "tc"
    with pytest.raises(MinisignError, match="wrong passphrase"):
        sign(b"d", enc, password="wrong")
    with pytest.raises(MinisignError, match="passphrase is needed"):
        sign(b"d", enc)


def test_encrypted_key_real_minisign_defaults():
    """minisign's real default cost (opslimit 33554432, memlimit 1 GiB -> N=2^20, r=8, p=1): must work on Windows,
    where hashlib.scrypt can't take maxmem >= 2^31."""
    import time
    from moatgate.minisign import (OPSLIMIT_SENSITIVE, MEMLIMIT_SENSITIVE, _scrypt_params, encrypt_secret,
                                     generate_keypair, public_key_of)
    assert _scrypt_params(OPSLIMIT_SENSITIVE, MEMLIMIT_SENSITIVE) == (1 << 20, 8, 1)
    pub, sec = generate_keypair("t")
    t0 = time.time()
    enc = encrypt_secret(sec, "a real passphrase")          # default = real parameters
    k = load_public_key(pub)
    assert public_key_of(enc, "a real passphrase").key_id == k.key_id
    assert verify(b"d", sign(b"d", enc, "tc", password="a real passphrase"), [k]) == "tc"
    assert time.time() - t0 < 120


def test_index_mirrors_fallback_and_rollback(tmp_path):
    import json as _json
    from moatgate.store.index import IndexClient, IndexSource
    key = (FIXTURES.parent / "keys" / "test-index.key").read_text()
    pub = load_public_key((FIXTURES / "index" / "test-index.pub").read_text())

    def make(d, date, plugins):
        d.mkdir()
        raw = _json.dumps({"schema": 1, "plugins": plugins, "boards": {}, "releases": []}).encode()
        (d / "index.json").write_bytes(raw)
        (d / "index.json.minisig").write_text(sign(raw, key, f"moatgate-index {date} file:index.json"))

    new, old, evil = tmp_path / "new", tmp_path / "old", tmp_path / "evil"
    make(new, "2026-11-15", [{"id": "a"}])
    make(old, "2026-11-01", [{"id": "old"}])
    make(evil, "2026-11-20", [{"id": "evil"}])
    (evil / "index.json").write_bytes(b'{"schema": 1, "plugins": [{"id": "tampered"}]}')  # signature no longer fits
    missing = tmp_path / "nothing-here"
    c = IndexClient(tmp_path / "cache", [IndexSource("official", f"{missing},{evil},{new}", [pub])])
    st = c.refresh()["official"]
    assert st.error is None and st.source == str(new) and [e["id"] for e in c.entries()] == ["a"]
    # an older signed index (e.g. a stale mirror) is refused; the cached newer one stays in use
    c.sources[0].url = str(old)
    st = c.refresh()["official"]
    assert "rollback" in st.error and [e["id"] for e in c.entries()] == ["a"]


def test_default_index_urls_and_links(tmp_path):
    from moatgate.config import DEFAULT_INDEX_URLS, load_settings
    s = load_settings(data_dir=tmp_path, index_url="")
    assert s.index_urls == list(DEFAULT_INDEX_URLS) and s.index_urls[0] == "https://index.moatgate.app"
    assert load_settings(data_dir=tmp_path, index_url="a, b").index_urls == ["a", "b"]
    assert s.links["home"] == "https://moatgate.app"
