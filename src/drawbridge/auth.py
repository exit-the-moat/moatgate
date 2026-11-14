"""v1 auth: one admin (password + session cookie) and hashed API keys; a Principal on every request.

Plan section 6: every request carries a principal from one auth dependency, so OIDC/SAML/local accounts can plug in
later without changing routes. API keys look like ``sk-dbr-<id>-<secret>``; only sha256(secret) is stored, the key is
shown once. Passwords use scrypt from the stdlib (argon2id comes with local accounts in phase 6, DECISIONS.md D-04).
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import secrets
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request

from .db import DB
from .errors import APIError

KEY_PREFIX = "sk-dbr-"
SESSION_COOKIE = "drawbridge_session"
CSRF_HEADER = "x-drawbridge-csrf"
SESSION_TTL_S = 7 * 24 * 3600


@dataclass
class Principal:
    kind: str                        # "admin" | "key"
    name: str
    is_admin: bool = False
    key_id: str | None = None
    via: str = "key"                 # "session" | "key"
    models: list[str] | None = None  # None = every model; else fnmatch patterns
    modalities: list[str] | None = None
    claude_aliases: dict[str, Any] = field(default_factory=lambda: {"enabled": False, "map": {}})
    rate_limit_rpm: int | None = None
    scopes: dict[str, Any] = field(default_factory=dict)

    def allows_model(self, name: str, modality: str | None = None) -> bool:
        if self.is_admin:
            return True
        if self.models is not None and not any(fnmatch.fnmatchcase(name, p) for p in self.models):
            return False
        if modality and self.modalities is not None and modality not in self.modalities:
            return False
        return True

    def resolve_alias(self, requested: str) -> str | None:
        """Map a ``claude-*`` id to a local model when this key has aliases on (plan section 5b, decision 14)."""
        ca = self.claude_aliases or {}
        if not ca.get("enabled"):
            return None
        for pattern, target in (ca.get("map") or {}).items():
            if fnmatch.fnmatchcase(requested, pattern):
                return target
        return None


# ---------------------------------------------------------------- passwords
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, s, h = stored.split("$")
        dk = hashlib.scrypt(pw.encode(), salt=base64.b64decode(s), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(dk, base64.b64decode(h))
    except Exception:
        return False


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


class AuthStore:
    def __init__(self, db: DB):
        self.db = db
        self._hits: dict[str, deque] = {}

    # ---- first start ----
    def bootstrap(self, admin_password: str | None, log) -> None:
        """Generate the admin password and an admin API key at first start; print them once (plan section 6)."""
        if self.db.one("SELECT 1 FROM admin WHERE id=1"):
            return
        pw = admin_password or secrets.token_urlsafe(12)
        self.db.execute("INSERT INTO admin(id,password_hash,created) VALUES(1,?,?)", (hash_password(pw), time.time()))
        key, _ = self.create_key("admin (first start)", owner="admin", scopes={"admin": True})
        if admin_password:
            log.warning("first start: admin password taken from DRAWBRIDGE_ADMIN_PASSWORD (dev only)")
        else:
            log.warning("first start: admin password (shown once): %s", pw)
        log.warning("first start: admin API key (shown once): %s", key)

    def set_password(self, pw: str) -> None:
        self.db.execute("UPDATE admin SET password_hash=? WHERE id=1", (hash_password(pw),))

    def check_password(self, pw: str) -> bool:
        r = self.db.one("SELECT password_hash FROM admin WHERE id=1")
        return bool(r) and verify_password(pw, r["password_hash"])

    # ---- sessions ----
    def new_session(self) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        self.db.execute("INSERT INTO sessions(token_hash,principal,created,expires) VALUES(?,?,?,?)",
                        (_sha(token), "admin", now, now + SESSION_TTL_S))
        return token

    def end_session(self, token: str) -> None:
        self.db.execute("DELETE FROM sessions WHERE token_hash=?", (_sha(token),))

    def session_principal(self, token: str) -> Principal | None:
        r = self.db.one("SELECT principal, expires FROM sessions WHERE token_hash=?", (_sha(token),))
        if not r or r["expires"] < time.time():
            return None
        return Principal(kind="admin", name="admin", is_admin=True, via="session")

    # ---- API keys ----
    def create_key(self, name: str, owner: str = "admin", scopes: dict | None = None,
                   claude_aliases: dict | None = None, rate_limit_rpm: int | None = None,
                   expires: float | None = None) -> tuple[str, dict]:
        kid = uuid.uuid4().hex[:8]
        secret = secrets.token_urlsafe(32)
        key = f"{KEY_PREFIX}{kid}-{secret}"
        scopes = scopes or {}
        ca = claude_aliases or {"enabled": False, "map": {}}
        self.db.execute(
            "INSERT INTO api_keys(id,name,secret_hash,owner,scopes,claude_aliases,rate_limit_rpm,expires,created)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (kid, name, _sha(secret), owner, json.dumps(scopes), json.dumps(ca), rate_limit_rpm, expires, time.time()))
        self.db.event("key.create", {"id": kid, "name": name})
        return key, self.key_info(kid)

    def key_info(self, kid: str) -> dict:
        r = self.db.one("SELECT * FROM api_keys WHERE id=?", (kid,))
        if not r:
            raise KeyError(kid)
        return {
            "id": r["id"], "name": r["name"], "owner": r["owner"], "hint": f"{KEY_PREFIX}{r['id']}-…",
            "scopes": json.loads(r["scopes"]), "claude_aliases": json.loads(r["claude_aliases"]),
            "rate_limit_rpm": r["rate_limit_rpm"], "expires": r["expires"], "created": r["created"],
            "last_used": r["last_used"], "revoked": r["revoked"],
        }

    def list_keys(self) -> list[dict]:
        return [self.key_info(r["id"]) for r in self.db.all("SELECT id FROM api_keys ORDER BY created")]

    def update_key(self, kid: str, **fields) -> dict:
        allowed = {"name", "scopes", "claude_aliases", "rate_limit_rpm", "expires"}
        for k, v in fields.items():
            if k not in allowed or v is None:
                continue
            if k in ("scopes", "claude_aliases"):
                v = json.dumps(v)
            self.db.execute(f"UPDATE api_keys SET {k}=? WHERE id=?", (v, kid))
        self.db.event("key.update", {"id": kid, "fields": sorted(k for k, v in fields.items() if v is not None)})
        return self.key_info(kid)

    def revoke_key(self, kid: str) -> None:
        self.db.execute("UPDATE api_keys SET revoked=? WHERE id=?", (time.time(), kid))
        self.db.event("key.revoke", {"id": kid})

    def key_principal(self, key: str) -> Principal | None:
        if not key.startswith(KEY_PREFIX):
            return None
        rest = key[len(KEY_PREFIX):]
        if "-" not in rest:
            return None
        kid, secret = rest.split("-", 1)
        r = self.db.one("SELECT * FROM api_keys WHERE id=?", (kid,))
        if not r or r["revoked"] or not hmac.compare_digest(r["secret_hash"], _sha(secret)):
            return None
        if r["expires"] and r["expires"] < time.time():
            return None
        self.db.execute("UPDATE api_keys SET last_used=? WHERE id=?", (time.time(), kid))
        scopes = json.loads(r["scopes"])
        return Principal(
            kind="key", name=r["name"], key_id=kid, via="key", is_admin=bool(scopes.get("admin")),
            models=scopes.get("models"), modalities=scopes.get("modalities"),
            claude_aliases=json.loads(r["claude_aliases"]), rate_limit_rpm=r["rate_limit_rpm"], scopes=scopes)

    def check_rate(self, p: Principal) -> None:
        """Per-key requests/minute limit (in memory, sliding window)."""
        if not p.rate_limit_rpm or not p.key_id:
            return
        now = time.monotonic()
        q = self._hits.setdefault(p.key_id, deque())
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= p.rate_limit_rpm:
            raise APIError(429, "rate_limit_error", f"API key '{p.name}' is over its limit of {p.rate_limit_rpm}"
                           " requests per minute", retry_after=int(60 - (now - q[0])) + 1)
        q.append(now)


def extract_key(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key")


async def get_principal(request: Request) -> Principal:
    """The one auth dependency. Bearer token or x-api-key (both API families), else the UI session cookie."""
    store: AuthStore = request.app.state.auth
    key = extract_key(request)
    p: Principal | None = None
    if key:
        p = store.key_principal(key)
        if not p:
            raise APIError(401, "authentication_error", "invalid API key")
    else:
        tok = request.cookies.get(SESSION_COOKIE)
        if tok:
            p = store.session_principal(tok)
            if p and request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != "1":
                raise APIError(403, "permission_error", f"missing {CSRF_HEADER} header for a cookie-authenticated "
                                                        "state-changing request")
    if not p:
        raise APIError(401, "authentication_error", "missing API key (Authorization: Bearer … or x-api-key)")
    store.check_rate(p)
    request.state.principal = p
    return p


async def require_admin(request: Request) -> Principal:
    p = await get_principal(request)
    if not p.is_admin:
        raise APIError(403, "permission_error", "admin only")
    return p
