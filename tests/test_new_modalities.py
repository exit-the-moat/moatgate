"""Tests for video/music async jobs, image edits, ring inventory, Prometheus /metrics, and the 11-plugin suite."""

from __future__ import annotations

import base64
import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from moatgate.app import create_app
from moatgate.control.inventory import fake_inventory
from moatgate.plugins.manifest import Manifest
from moatgate_runner.fakes import placeholder_png

from conftest import ADMIN_PW, make_settings
from helpers import apply, download_all

SIBLINGS_ROOT = Path(__file__).resolve().parents[2]
SIBLING_PLUGINS = sorted(
    p for p in SIBLINGS_ROOT.glob("moatgate-plugin-*")
    if (p / "moatgate.yaml").is_file()
)
SIBLING_INDEX = SIBLINGS_ROOT / "moatgate-index"


def _write_plugin(root: Path, pid: str, data: dict) -> None:
    d = root / pid
    d.mkdir(parents=True, exist_ok=True)
    (d / "moatgate.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def _auth(client: TestClient) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"password": ADMIN_PW})
    assert r.status_code == 200
    r = client.post("/api/keys", json={"name": "modal-test", "scopes": {"admin": True}},
                    headers={"x-moatgate-csrf": "1"})
    assert r.status_code == 201
    client.cookies.clear()
    return {"Authorization": f"Bearer {r.json()['key']}"}


def test_ring_inventory_and_manifest_extensions():
    pairs = fake_inventory(4)
    assert pairs.connected([0, 1]) and not pairs.connected([1, 2])
    ring = fake_inventory(4, "ring")
    assert ring.connected([0, 1, 2, 3])
    assert ring.connected([0, 1, 2]) and ring.connected([2, 3, 0])
    assert ring.reset_group(0) == [0, 1, 2, 3]

    m = Manifest.model_validate({
        "schema": 1,
        "id": "test-music",
        "version": "1.0.0",
        "display_name": "Test Music",
        "modality": "music",
        "api": ["POST /v1/audio/music"],
        "model_names": ["test-music"],
        "runtime": {"entry": ["python", "-m", "adapter.server"]},
        "topologies": [{"name": "card", "cards": 1}],
        "licence": {"spdx": "LicenseRef-Test", "osi": False, "attribution": "Test Attr", "ai_disclosure": True},
    })
    assert m.modality == "music"
    assert m.licence.osi is False and m.licence.attribution == "Test Attr" and m.licence.ai_disclosure is True

    m_img = Manifest.model_validate({
        "schema": 1,
        "id": "test-img",
        "version": "1.0.0",
        "display_name": "Test Img",
        "modality": "image",
        "api": ["POST /v1/images/generations", "POST /v1/images/edits"],
        "model_names": ["test-img"],
        "runtime": {"entry": ["python", "-m", "adapter.server"]},
        "topologies": [{"name": "card", "cards": 1}],
        "licence": {"spdx": "Apache-2.0"},
    })
    assert "POST /v1/images/edits" in m_img.api


def test_video_music_jobs_image_edits_and_metrics(tmp_path):
    pdir = tmp_path / "plugins"
    _write_plugin(pdir, "gen-img", {
        "schema": 1, "id": "gen-img", "version": "1.0.0", "display_name": "Gen Img",
        "modality": "image", "api": ["POST /v1/images/generations", "POST /v1/images/edits"],
        "model_names": ["gen-img"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "image"]},
        "topologies": [{"name": "1card", "cards": 1}],
        "licence": {"spdx": "Apache-2.0", "ai_disclosure": True},
    })
    _write_plugin(pdir, "gen-vid", {
        "schema": 1, "id": "gen-vid", "version": "1.0.0", "display_name": "Gen Vid",
        "modality": "video", "api": ["POST /v1/videos"],
        "model_names": ["gen-vid"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "video"]},
        "topologies": [{"name": "1card", "cards": 1}],
        "licence": {"spdx": "Apache-2.0", "ai_disclosure": True},
    })
    _write_plugin(pdir, "gen-mus", {
        "schema": 1, "id": "gen-mus", "version": "1.0.0", "display_name": "Gen Mus",
        "modality": "music", "api": ["POST /v1/audio/music"],
        "model_names": ["gen-mus"], "fake": True,
        "runtime": {"entry": ["python", "-m", "moatgate_runner.fakes", "--modality", "music"]},
        "topologies": [{"name": "1card", "cards": 1}],
        "licence": {"spdx": "Apache-2.0", "attribution": "Built for test", "ai_disclosure": True},
    })

    s = make_settings(tmp_path, dev_plugin_dirs=[pdir], fake_cards=4, fake_links="ring")
    with TestClient(create_app(s)) as c:
        admin = _auth(c)
        download_all(c, admin)
        sw = apply(c, admin, [
            {"plugin": "gen-img", "topology": "1card", "cards": [0]},
            {"plugin": "gen-vid", "topology": "1card", "cards": [1]},
            {"plugin": "gen-mus", "topology": "1card", "cards": [2]},
        ])
        assert sw["state"] == "done", sw["log"]

        # Image edits (JSON + multipart)
        png = placeholder_png(16, 16, "ref", 0)
        r = c.post("/v1/images/edits", json={
            "model": "gen-img", "prompt": "sunset", "size": "1024x1024",
            "images": [base64.b64encode(png).decode()], "response_format": "b64_json",
        }, headers=admin)
        assert r.status_code == 200 and r.json()["data"][0]["b64_json"]
        r2 = c.post("/v1/images/edits", data={"model": "gen-img", "prompt": "dawn", "size": "1024x1024"},
                    files={"image": ("ref.png", png, "image/png")}, headers=admin)
        assert r2.status_code == 200 and "/outputs/images/" in r2.json()["data"][0]["url"]

        # Video async job
        rv = c.post("/v1/videos", json={"model": "gen-vid", "prompt": "castle", "size": "832x480", "frames": 25},
                    headers=admin)
        assert rv.status_code == 202, rv.text
        vid_id = rv.json()["id"]
        vjob = None
        for _ in range(100):
            vjob = c.get(f"/v1/videos/{vid_id}", headers=admin).json()
            if vjob["status"] in ("completed", "failed"):
                break
            time.sleep(0.05)
        assert vjob and vjob["status"] == "completed", vjob
        assert vjob["result"]["ai_generated"] is True
        vurl = "/" + vjob["result"]["url"].split("/", 3)[-1]
        assert c.get(vurl, headers=admin).status_code == 200
        if vjob["result"].get("poster_url"):
            purl = "/" + vjob["result"]["poster_url"].split("/", 3)[-1]
            assert c.get(purl, headers=admin).content[:8] == b"\x89PNG\r\n\x1a\n"
        assert any(j["id"] == vid_id for j in c.get("/v1/videos", headers=admin).json()["data"])

        # Music async job
        rm = c.post("/v1/audio/music", json={"model": "gen-mus", "caption": "rock", "lyrics": "[Verse]\nhi",
                                             "duration_s": 2}, headers=admin)
        assert rm.status_code == 202, rm.text
        mus_id = rm.json()["id"]
        mjob = None
        for _ in range(100):
            mjob = c.get(f"/v1/audio/music/{mus_id}", headers=admin).json()
            if mjob["status"] in ("completed", "failed"):
                break
            time.sleep(0.05)
        assert mjob and mjob["status"] == "completed", mjob
        murl = "/" + mjob["result"]["url"].split("/", 3)[-1]
        wav = c.get(murl, headers=admin)
        assert wav.status_code == 200 and wav.content[:4] == b"RIFF"

        # Prometheus /metrics (requires auth by default; opt-in MOATGATE_METRICS_PUBLIC=1 for unauthenticated)
        assert c.get("/metrics").status_code == 401
        pm = c.get("/metrics", headers=admin)
        assert pm.status_code == 200
        assert "moatgate_cards_total 4" in pm.text
        assert "moatgate_instances_total 3" in pm.text
        assert 'moatgate_jobs_total{kind="video",status="completed"} 1' in pm.text
        assert 'moatgate_jobs_total{kind="music",status="completed"} 1' in pm.text

        # Delete jobs
        assert c.delete(f"/v1/videos/{vid_id}", headers=admin).status_code == 200
        assert c.get(f"/v1/videos/{vid_id}", headers=admin).status_code == 404
        assert c.delete(f"/v1/audio/music/{mus_id}", headers=admin).status_code == 200


def test_sibling_plugins_and_signed_index(tmp_path):
    if len(SIBLING_PLUGINS) < 10 or not (SIBLING_INDEX / "index.json").is_file():
        return
    s = make_settings(
        tmp_path,
        dev_plugin_dirs=SIBLING_PLUGINS,
        fake_plugin_sources=[SIBLINGS_ROOT],
        fake_cards=4,
        fake_links="ring",
        index_url=str(SIBLING_INDEX),
        index_pubkeys=[SIBLING_INDEX / "keys" / "moatgate-index.pub"],
    )
    with TestClient(create_app(s)) as c:
        admin = _auth(c)
        st = c.get("/api/state", headers=admin).json()
        assert st["plugin_errors"] == []
        ids = {p["id"] for p in st["plugins"]}
        assert ids == {
            "drama3", "inkling2-mini", "ltx25", "minimax-h3", "minimax-h3-image",
            "minimax-music3", "muse-glimmer-15-30b", "qwen-image-21", "qwen-image-2512", "qwen38-27b",
            "qwen38-flash-next", "qwen4-35b-a3b", "seedvr2-7b", "whisper",
        }
        rf = c.post("/api/store/refresh", headers=admin).json()
        assert rf["official"]["error"] is None and rf["official"]["plugins"] >= 13
        matrix = c.get("/api/store/matrix", headers=admin).json()["data"]
        mm3 = next(r for r in matrix if r["id"] == "minimax-music3")
        assert mm3["columns"]["3"]["status"] == "fits_now"
