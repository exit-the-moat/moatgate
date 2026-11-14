from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"
ADMIN_PW = "test-admin-pw"


def make_settings(tmp_path: Path, **kw):
    from drawbridge.config import load_settings

    s = load_settings(
        data_dir=tmp_path / "data", fake=True, admin_password=ADMIN_PW,
        dev_plugin_dirs=[FIXTURES / "plugins"], fake_plugin_sources=[FIXTURES / "plugin-sources"],
        fake_speed=0.02, fake_cards=2, drain_timeout_s=2.0, stop_timeout_s=10.0,
        index_url=str(FIXTURES / "index"), index_pubkeys=[FIXTURES / "index" / "test-index.pub"],
        log_level="WARNING",
    )
    for k, v in kw.items():
        setattr(s, k, v)
    return s


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path)


@pytest.fixture
def client(settings):
    from drawbridge.app import create_app

    app = create_app(settings)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def admin_key(client):
    r = client.post("/api/auth/login", json={"password": ADMIN_PW})
    assert r.status_code == 200
    r = client.post("/api/keys", json={"name": "test admin", "scopes": {"admin": True}},
                    headers={"x-drawbridge-csrf": "1"})
    assert r.status_code == 201, r.text
    client.cookies.clear()
    return r.json()["key"]


@pytest.fixture
def admin(admin_key):
    return {"Authorization": f"Bearer {admin_key}"}
