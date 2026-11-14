from drawbridge.auth import hash_password, verify_password
from drawbridge.log import redact

from conftest import ADMIN_PW


def test_password_hash_roundtrip():
    h = hash_password("hunter22")
    assert verify_password("hunter22", h)
    assert not verify_password("hunter23", h)


def test_health_is_public(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["fake"] is True
    assert r.headers["request-id"].startswith("req_")


def test_management_needs_auth(client):
    r = client.get("/api/keys")
    assert r.status_code == 401
    assert r.json()["type"] == "authentication_error"


def test_login_session_and_csrf(client):
    assert client.post("/api/auth/login", json={"password": "nope"}).status_code == 401
    assert client.post("/api/auth/login", json={"password": ADMIN_PW}).status_code == 200
    assert client.get("/api/auth/me").json()["via"] == "session"
    # state-changing call with the cookie but without the CSRF header is refused
    assert client.post("/api/keys", json={"name": "x"}).status_code == 403
    r = client.post("/api/keys", json={"name": "x"}, headers={"x-drawbridge-csrf": "1"})
    assert r.status_code == 201
    assert r.json()["key"].startswith("sk-dbr-")
    client.post("/api/auth/logout", headers={"x-drawbridge-csrf": "1"})
    assert client.get("/api/auth/me").status_code == 401


def test_keys_hashed_scoped_revocable(client, admin):
    r = client.post("/api/keys", json={"name": "chat only", "scopes": {"modalities": ["chat"]}}, headers=admin)
    key = r.json()["key"]
    kid = r.json()["id"]
    # the secret is not stored in clear
    row = client.app.state.db.one("SELECT secret_hash FROM api_keys WHERE id=?", (kid,))
    assert key.split("-", 3)[3] not in row["secret_hash"]
    me = client.get("/api/auth/me", headers={"x-api-key": key}).json()
    assert me["is_admin"] is False
    assert client.get("/api/keys", headers={"x-api-key": key}).status_code == 403
    assert client.delete(f"/api/keys/{kid}", headers=admin).status_code == 200
    assert client.get("/api/auth/me", headers={"x-api-key": key}).status_code == 401
    listed = client.get("/api/keys", headers=admin).json()["data"]
    assert all("secret" not in k for k in listed)


def test_rate_limit(client, admin):
    key = client.post("/api/keys", json={"name": "slow", "rate_limit_rpm": 2}, headers=admin).json()["key"]
    h = {"Authorization": f"Bearer {key}"}
    assert client.get("/api/auth/me", headers=h).status_code == 200
    assert client.get("/api/auth/me", headers=h).status_code == 200
    r = client.get("/api/auth/me", headers=h)
    assert r.status_code == 429 and "retry-after" in r.headers


def test_redaction():
    s = redact("key sk-dbr-0123abcd-SECRETsecret_xyz and hf_abcdefghijklmnop")
    assert "SECRET" not in s and "hf_abcdefgh" not in s
