"""Tests for one-click Hugging Face download + local plugin quantization."""

from __future__ import annotations

import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from conftest import ADMIN_PW, make_settings


def test_download_and_quantize_one_click_and_requantize(tmp_path: Path):
    pdir = tmp_path / "plugins" / "quant-demo"
    pdir.mkdir(parents=True)
    manifest = {
        "schema": 1,
        "id": "quant-demo",
        "version": "1.0.0",
        "display_name": "Quant Demo",
        "summary": "Demo plugin with local quantization",
        "modality": "image",
        "api": ["POST /v1/images/generations"],
        "model_names": ["quant-demo-1"],
        "runtime": {"tt_metal": "none", "entry": ["python", "-m", "adapter.server"]},
        "topologies": [{"name": "1card", "cards": 1}],
        "models": [
            {
                "repo": "example-org/Quant-Demo-Model",
                "revision": "main",
                "local_name": "quant-demo-model",
                "size_gb": 12.5,
                "licence": "Community License (User-Sourced HF Download)",
                "quantize": {
                    "entry": ["python", "-u", "-m", "adapter.quantize"],
                    "label": "Local BF8/BF4 quantization",
                    "format": "bf8+bf4",
                    "cache_subdir": "quant_cache",
                },
            }
        ],
        "licence": {
            "spdx": "LicenseRef-Example-Community",
            "osi": False,
            "ai_disclosure": True,
            "summary": "User is responsible for Hugging Face download and licence compliance.",
            "restrictions": ["Check territorial & usage restrictions before downloading from Hugging Face"],
        },
        "fake": True,
    }
    (pdir / "moatgate.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")

    s = make_settings(tmp_path, dev_plugin_dirs=[tmp_path / "plugins"])
    from moatgate.app import create_app

    app = create_app(s)
    with TestClient(app) as client:
        r = client.post("/api/auth/login", json={"password": ADMIN_PW})
        assert r.status_code == 200
        hdrs = {"x-moatgate-csrf": "1"}

        # 1. Verify /api/models exposes quantize metadata
        r = client.get("/api/models", headers=hdrs)
        assert r.status_code == 200
        w = next(x for x in r.json()["weights"] if x["repo"] == "example-org/Quant-Demo-Model")
        assert w["quantize"]["format"] == "bf8+bf4"
        assert w["quantize_plugin"] == "quant-demo"

        # 2. One-click Accept, download & quantize
        r = client.post(
            "/api/downloads",
            json={"repo": "example-org/Quant-Demo-Model", "revision": "main", "accept_licence": True},
            headers=hdrs,
        )
        assert r.status_code == 202

        t0 = time.time()
        while time.time() - t0 < 10.0:
            items = client.get("/api/models", headers=hdrs).json()["weights"]
            cur = next(x for x in items if x["repo"] == "example-org/Quant-Demo-Model")
            if cur["state"] == "downloaded":
                break
            time.sleep(0.05)
        assert cur["state"] == "downloaded"

        qfile = s.cache_dir / "quant-demo" / "quant_cache" / "QUANTIZED.txt"
        assert qfile.is_file()
        assert "bf8+bf4" in qfile.read_text(encoding="utf-8")

        # 3. Re-quantize endpoint works on already-downloaded weights
        qfile.unlink()
        r = client.post(
            "/api/downloads/quantize",
            json={"repo": "example-org/Quant-Demo-Model", "revision": "main"},
            headers=hdrs,
        )
        assert r.status_code == 202
        t0 = time.time()
        while time.time() - t0 < 10.0:
            if qfile.is_file():
                items = client.get("/api/models", headers=hdrs).json()["weights"]
                cur = next(x for x in items if x["repo"] == "example-org/Quant-Demo-Model")
                if cur["state"] == "downloaded":
                    break
            time.sleep(0.05)
        assert qfile.is_file()
