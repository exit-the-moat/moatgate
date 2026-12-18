"""v1 auth: one admin (password + session cookie) and hashed API keys; a Principal on every request.

Plan section 6: every request carries a principal from one auth dependency, so OIDC/SAML/local accounts can plug in
later without changing routes. API keys look like ``sk-mg-<id>-<secret>``; only sha256(secret) is stored, the key is
shown once. Passwords use scrypt from the stdlib (argon2id comes with local accounts in phase 6, DECISIONS.md D-04).
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request

from .db import DB
from .errors import APIError

KEY_PREFIX = "sk-mg-"
SESSION_COOKIE = "moatgate_session"
CSRF_HEADER = "x-moatgate-csrf"
SESSION_TTL_S = 7 * 24 * 3600
ROLES = ("admin", "operator", "user", "viewer")


@dataclass
class Principal:
    kind: str                        # "admin" | "user" | "key"
    name: str
    is_admin: bool = False
    role: str = "user"               # "admin" | "operator" | "user" | "viewer"
    key_id: str | None = None
    via: str = "key"                 # "session" | "key"
    models: list[str] | None = None  # None = every model; else fnmatch patterns
    modalities: list[str] | None = None
    claude_aliases: dict[str, Any] = field(default_factory=lambda: {"enabled": False, "map": {}})
    rate_limit_rpm: int | None = None
    scopes: dict[str, Any] = field(default_factory=dict)

    @property
    def can_operate(self) -> bool:
        return self.is_admin or self.role in ("admin", "operator")

    @property
    def can_write(self) -> bool:
        return self.is_admin or self.role != "viewer"

    @property
    def owner_id(self) -> str:
        return f"key:{self.key_id}" if self.key_id else self.name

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
# Precomputed constant scrypt hash (16-byte salt, 32-byte digest) used for constant-time
# rejection of unknown or disabled usernames so login timing cannot enumerate accounts.
_DUMMY_PASSWORD_HASH = (
    "scrypt$"
    + base64.b64encode(b"moatgate-dummy-s").decode()
    + "$"
    + base64.b64encode(b"\x00" * 32).decode()
)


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
        self._auth_fails: dict[str, deque] = {}

    def _auth_limit(self) -> tuple[int, float]:
        try:
            max_attempts = max(3, int(os.environ.get("MOATGATE_LOGIN_MAX_ATTEMPTS", "10")))
        except ValueError:
            max_attempts = 10
        try:
            window_s = max(10.0, float(os.environ.get("MOATGATE_LOGIN_WINDOW_S", "300")))
        except ValueError:
            window_s = 300.0
        return max_attempts, window_s

    def _auth_max_buckets(self) -> int:
        try:
            return max(16, int(os.environ.get("MOATGATE_AUTH_FAIL_MAX_BUCKETS", "1024")))
        except ValueError:
            return 1024

    def _prune_auth_fails(self, now: float, window_s: float, max_buckets: int) -> None:
        expired = []
        for k, q in self._auth_fails.items():
            while q and now - q[0] > window_s:
                q.popleft()
            if not q:
                expired.append(k)
        for k in expired:
            self._auth_fails.pop(k, None)
        while len(self._auth_fails) > max_buckets:
            oldest = next(iter(self._auth_fails))
            self._auth_fails.pop(oldest, None)

    def check_auth_throttle(self, *buckets: str, multiplier: int = 1) -> None:
        max_attempts, window_s = self._auth_limit()
        limit = max(1, max_attempts * max(1, int(multiplier)))
        now = time.monotonic()
        for b in buckets:
            q = self._auth_fails.get(b)
            if not q:
                continue
            while q and now - q[0] > window_s:
                q.popleft()
            if not q:
                self._auth_fails.pop(b, None)
                continue
            if len(q) >= limit:
                backoff_s = min(window_s, float(2 ** min(10, len(q) - limit + 1)))
                elapsed = now - q[-1]
                if elapsed < backoff_s:
                    retry = max(1, int(backoff_s - elapsed) + 1)
                    raise APIError(
                        429,
                        "rate_limit_error",
                        "too many failed authentication attempts; try again later",
                        retry_after=retry,
                    )

    def record_auth_failure(self, *buckets: str) -> None:
        max_attempts, window_s = self._auth_limit()
        max_buckets = self._auth_max_buckets()
        now = time.monotonic()
        maxlen = max(max_attempts * 4, 64)
        for b in buckets:
            q = self._auth_fails.pop(b, None)
            if q is None:
                q = deque(maxlen=maxlen)
            while q and now - q[0] > window_s:
                q.popleft()
            q.append(now)
            self._auth_fails[b] = q
        self._prune_auth_fails(now, window_s, max_buckets)

    def clear_auth_failures(self, *buckets: str) -> None:
        for b in buckets:
            self._auth_fails.pop(b, None)

    def reserve_auth_attempt(self, *bucket_specs: str | tuple[str, int]) -> float:
        """Atomically check throttle limits and pre-charge an attempt before awaiting async verification.

        Each item in ``bucket_specs`` is either a bucket name (multiplier=1) or ``(bucket, multiplier)``.
        Returns the timestamp token charged into every bucket so callers can call ``release_auth_attempt``
        to undo only this attempt on success without clearing prior unrelated failures in shared buckets.
        """
        specs: list[tuple[str, int]] = [
            (s, 1) if isinstance(s, str) else (s[0], max(1, int(s[1])))
            for s in bucket_specs
        ]
        max_attempts, window_s = self._auth_limit()
        max_buckets = self._auth_max_buckets()
        now = time.monotonic()
        for b, mult in specs:
            limit = max(1, max_attempts * mult)
            q = self._auth_fails.get(b)
            if not q:
                continue
            while q and now - q[0] > window_s:
                q.popleft()
            if not q:
                self._auth_fails.pop(b, None)
                continue
            if len(q) >= limit:
                backoff_s = min(window_s, float(2 ** min(10, len(q) - limit + 1)))
                elapsed = now - q[-1]
                if elapsed < backoff_s:
                    retry = max(1, int(backoff_s - elapsed) + 1)
                    raise APIError(
                        429,
                        "rate_limit_error",
                        "too many failed authentication attempts; try again later",
                        retry_after=retry,
                    )
        maxlen = max(max_attempts * 4, 64)
        for b, _mult in specs:
            q = self._auth_fails.pop(b, None)
            if q is None:
                q = deque(maxlen=maxlen)
            while q and now - q[0] > window_s:
                q.popleft()
            q.append(now)
            self._auth_fails[b] = q
        self._prune_auth_fails(now, window_s, max_buckets)
        return now

    def release_auth_attempt(self, token: float, *buckets: str) -> None:
        """Remove a single previously reserved attempt token from the given buckets."""
        for b in buckets:
            q = self._auth_fails.get(b)
            if not q:
                continue
            try:
                q.remove(token)
            except ValueError:
                pass
            if not q:
                self._auth_fails.pop(b, None)

    # ---- first start ----
    def bootstrap(self, admin_password: str | None, log) -> None:
        """Generate the admin password and an admin API key at first start; print them once (plan section 6)."""
        if self.db.one("SELECT 1 FROM admin WHERE id=1"):
            if not self.db.one("SELECT 1 FROM users WHERE username='admin'"):
                adm = self.db.one("SELECT password_hash, created FROM admin WHERE id=1")
                self.db.execute("INSERT INTO users(username,role,pw_hash,email,disabled,created) VALUES(?,?,?,?,0,?)",
                                ("admin", "admin", adm["password_hash"], "", adm["created"]))
            return
        pw = admin_password or secrets.token_urlsafe(12)
        pw_h = hash_password(pw)
        now = time.time()
        self.db.execute("INSERT INTO admin(id,password_hash,created) VALUES(1,?,?)", (pw_h, now))
        self.db.execute("INSERT OR REPLACE INTO users(username,role,pw_hash,email,disabled,created) "
                        "VALUES('admin','admin',?,'',0,?)", (pw_h, now))
        key, _ = self.create_key("admin (first start)", owner="admin", scopes={"admin": True})
        if admin_password:
            log.warning("first start: admin password taken from MOATGATE_ADMIN_PASSWORD (dev only)")
        else:
            log.warning("first start: admin password (shown once): %s", pw)
        log.warning("first start: admin API key (shown once): %s", key)

    def set_password(self, pw: str, username: str = "admin") -> None:
        pw_h = hash_password(pw)
        if username == "admin":
            self.db.execute("UPDATE admin SET password_hash=? WHERE id=1", (pw_h,))
        self.db.execute("UPDATE users SET pw_hash=? WHERE username=?", (pw_h, username))
        self.db.execute("DELETE FROM sessions WHERE principal=?", (username,))

    def check_password(self, pw: str, username: str = "admin") -> str | None:
        """Verify username/password and return the verified role name, or None on failure."""
        if username == "admin":
            r = self.db.one("SELECT password_hash FROM admin WHERE id=1")
            stored = r["password_hash"] if r else _DUMMY_PASSWORD_HASH
            ok = verify_password(pw, stored)
            if r and ok:
                self.db.execute("UPDATE users SET last_seen=? WHERE username='admin'", (time.time(),))
                return "admin"
            return None
        u = self.db.one("SELECT role, pw_hash, disabled FROM users WHERE username=?", (username,))
        if not u or u["disabled"]:
            verify_password(pw, _DUMMY_PASSWORD_HASH)
            return None
        if not verify_password(pw, u["pw_hash"]):
            return None
        self.db.execute("UPDATE users SET last_seen=? WHERE username=?", (time.time(), username))
        return u["role"]

    # ---- multi-user accounts & OIDC ----
    def list_users(self) -> list[dict]:
        rows = self.db.all(
            "SELECT username,role,email,disabled,created,last_seen,totp_enabled FROM users ORDER BY created"
        )
        return [dict(r) for r in rows]

    def create_user(self, username: str, password: str, role: str = "user", email: str = "") -> dict:
        if role not in ROLES:
            raise APIError(400, "invalid_request_error", f"role must be one of {ROLES}")
        if self.db.one("SELECT 1 FROM users WHERE username=?", (username,)):
            raise APIError(409, "invalid_request_error", f"user '{username}' already exists")
        now = time.time()
        self.db.execute(
            "INSERT INTO users(username,role,pw_hash,email,disabled,created) VALUES(?,?,?,?,0,?)",
            (username, role, hash_password(password), email, now),
        )
        self.db.event("user.create", {"username": username, "role": role})
        return {"username": username, "role": role, "email": email, "disabled": 0, "created": now, "last_seen": None}

    def update_user(self, username: str, role: str | None = None, password: str | None = None,
                    email: str | None = None, disabled: bool | None = None) -> dict:
        if not self.db.one("SELECT 1 FROM users WHERE username=?", (username,)):
            raise APIError(404, "not_found_error", f"user '{username}' not found")
        if role is not None:
            if role not in ROLES:
                raise APIError(400, "invalid_request_error", f"role must be one of {ROLES}")
            if username == "admin" and role != "admin":
                raise APIError(400, "invalid_request_error", "cannot demote built-in admin account")
            self.db.execute("UPDATE users SET role=? WHERE username=?", (role, username))
        if password is not None:
            self.set_password(password, username=username)
        if email is not None:
            self.db.execute("UPDATE users SET email=? WHERE username=?", (email, username))
        if disabled is not None:
            if username == "admin" and disabled:
                raise APIError(400, "invalid_request_error", "cannot disable built-in admin account")
            self.db.execute("UPDATE users SET disabled=? WHERE username=?", (int(disabled), username))
            if disabled:
                self.db.execute("DELETE FROM sessions WHERE principal=?", (username,))
        r = self.db.one("SELECT username,role,email,disabled,created,last_seen FROM users WHERE username=?", (username,))
        self.db.event("user.update", {"username": username})
        return dict(r)

    def delete_user(self, username: str) -> None:
        if username == "admin":
            raise APIError(400, "invalid_request_error", "cannot delete built-in admin account")
        now = time.time()
        self.db.execute("DELETE FROM users WHERE username=?", (username,))
        self.db.execute("DELETE FROM sessions WHERE principal=?", (username,))
        self.db.execute("UPDATE api_keys SET revoked=? WHERE owner=? AND revoked IS NULL", (now, username))
        self.db.event("user.delete", {"username": username})

    def get_oidc_config(self) -> dict:
        raw = self.db.get_meta("oidc_config")
        cfg = json.loads(raw) if raw else {
            "enabled": False,
            "issuer_url": "",
            "client_id": "",
            "redirect_uri": "",
            "default_role": "user",
            "scopes": "openid profile email",
        }
        has_secret = bool(cfg.pop("client_secret", None))
        return {**cfg, "client_secret_set": has_secret}

    def set_oidc_config(self, body: dict) -> dict:
        if body.get("default_role") is not None and body["default_role"] not in ROLES:
            raise APIError(400, "invalid_request_error", f"default_role must be one of {ROLES}")
        cur = json.loads(self.db.get_meta("oidc_config") or "{}")
        for k in ("enabled", "issuer_url", "client_id", "redirect_uri", "default_role", "scopes"):
            if k in body and body[k] is not None:
                cur[k] = body[k]
        if body.get("client_secret"):
            cur["client_secret"] = body["client_secret"]
        self.db.set_meta("oidc_config", json.dumps(cur))
        self.db.event("auth.oidc_config", {"enabled": bool(cur.get("enabled")), "issuer_url": cur.get("issuer_url")})
        return self.get_oidc_config()

    # ---- TOTP 2FA ----
    def totp_status(self, username: str) -> dict:
        r = self.db.one(
            "SELECT totp_secret, totp_enabled, totp_recovery_hashes FROM users WHERE username=?",
            (username,),
        )
        if not r:
            return {"enabled": False, "has_pending": False, "recovery_remaining": 0}
        hashes = json.loads(r["totp_recovery_hashes"] or "[]")
        return {
            "enabled": bool(r["totp_enabled"]),
            "has_pending": bool(r["totp_secret"]) and not bool(r["totp_enabled"]),
            "recovery_remaining": len(hashes),
        }

    def totp_begin_setup(self, username: str) -> dict:
        from .totp import generate_secret, provisioning_uri
        r = self.db.one("SELECT totp_enabled FROM users WHERE username=?", (username,))
        if not r:
            raise APIError(404, "not_found_error", f"user '{username}' not found")
        if r["totp_enabled"]:
            raise APIError(409, "invalid_request_error", "TOTP 2FA is already enabled; disable it first")
        sec = generate_secret()
        self.db.execute(
            "UPDATE users SET totp_secret=?, totp_enabled=0, totp_recovery_hashes='[]', totp_last_step=NULL "
            "WHERE username=?",
            (sec, username),
        )
        return {
            "secret": sec,
            "otpauth_uri": provisioning_uri(sec, username, issuer="Moatgate"),
            "issuer": "Moatgate",
            "account": username,
        }

    def totp_confirm_enable(self, username: str, code: str) -> dict:
        from .totp import generate_recovery_codes, hash_recovery_code, verify_totp
        r = self.db.one("SELECT totp_secret, totp_enabled FROM users WHERE username=?", (username,))
        if not r:
            raise APIError(404, "not_found_error", f"user '{username}' not found")
        if r["totp_enabled"]:
            raise APIError(409, "invalid_request_error", "TOTP 2FA is already enabled")
        if not r["totp_secret"]:
            raise APIError(400, "invalid_request_error", "start TOTP setup first")
        step = verify_totp(r["totp_secret"], code)
        if step is None:
            raise APIError(400, "invalid_request_error", "invalid 6-digit authenticator code")
        recovery_codes = generate_recovery_codes(8)
        hashes = [hash_recovery_code(c) for c in recovery_codes]
        self.db.execute(
            "UPDATE users SET totp_enabled=1, totp_recovery_hashes=?, totp_last_step=? WHERE username=?",
            (json.dumps(hashes), step, username),
        )
        self.db.event("auth.totp_enabled", {"username": username}, username)
        return {"enabled": True, "recovery_codes": recovery_codes, "shown_once": True}

    def verify_user_totp(self, username: str, code: str) -> bool:
        from .totp import hash_recovery_code, verify_totp
        r = self.db.one(
            "SELECT totp_secret, totp_enabled, totp_recovery_hashes, totp_last_step FROM users WHERE username=?",
            (username,),
        )
        if not r or not r["totp_enabled"]:
            return True
        if not r["totp_secret"]:
            return False
        step = verify_totp(r["totp_secret"], code, last_step=r["totp_last_step"])
        if step is not None:
            self.db.execute("UPDATE users SET totp_last_step=? WHERE username=?", (step, username))
            return True
        cand_h = hash_recovery_code(code)
        hashes = json.loads(r["totp_recovery_hashes"] or "[]")
        for idx, stored_h in enumerate(hashes):
            if hmac.compare_digest(cand_h, stored_h):
                remaining = hashes[:idx] + hashes[idx + 1:]
                self.db.execute(
                    "UPDATE users SET totp_recovery_hashes=? WHERE username=?",
                    (json.dumps(remaining), username),
                )
                self.db.event("auth.totp_recovery_used", {"username": username, "remaining": len(remaining)}, username)
                return True
        return False

    def totp_disable(self, username: str, password: str, code: str) -> dict:
        if not self.check_password(password, username=username):
            raise APIError(401, "authentication_error", "wrong password")
        if not self.verify_user_totp(username, code):
            raise APIError(401, "authentication_error", "invalid authenticator or recovery code")
        self.db.execute(
            "UPDATE users SET totp_secret=NULL, totp_enabled=0, totp_recovery_hashes='[]', totp_last_step=NULL "
            "WHERE username=?",
            (username,),
        )
        self.db.event("auth.totp_disabled", {"username": username}, username)
        return {"enabled": False}

    def totp_admin_reset(self, username: str, actor: str = "admin") -> dict:
        if not self.db.one("SELECT 1 FROM users WHERE username=?", (username,)):
            raise APIError(404, "not_found_error", f"user '{username}' not found")
        self.db.execute(
            "UPDATE users SET totp_secret=NULL, totp_enabled=0, totp_recovery_hashes='[]', totp_last_step=NULL "
            "WHERE username=?",
            (username,),
        )
        self.db.event("auth.totp_reset", {"username": username}, actor)
        return {"username": username, "totp_enabled": False}

    # ---- sessions ----
    def new_session(self, principal: str = "admin") -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        self.db.execute("INSERT INTO sessions(token_hash,principal,created,expires) VALUES(?,?,?,?)",
                        (_sha(token), principal, now, now + SESSION_TTL_S))
        return token

    def end_session(self, token: str) -> None:
        self.db.execute("DELETE FROM sessions WHERE token_hash=?", (_sha(token),))

    def session_principal(self, token: str) -> Principal | None:
        r = self.db.one("SELECT principal, expires FROM sessions WHERE token_hash=?", (_sha(token),))
        if not r or r["expires"] < time.time():
            return None
        uname = r["principal"] or "admin"
        if uname == "admin":
            return Principal(kind="admin", name="admin", is_admin=True, role="admin", via="session")
        u = self.db.one("SELECT username,role,disabled FROM users WHERE username=?", (uname,))
        if not u or u["disabled"]:
            return None
        role = u["role"]
        return Principal(kind="user", name=u["username"], is_admin=(role == "admin"), role=role, via="session")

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
        self.key_info(kid)  # raises KeyError if not found
        allowed = {"name", "scopes", "claude_aliases", "rate_limit_rpm", "expires"}
        nullable = {"rate_limit_rpm", "expires"}
        updated_fields: list[str] = []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if v is None and k not in nullable:
                continue
            if k == "rate_limit_rpm" and v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 1):
                raise APIError(400, "invalid_request_error", "rate_limit_rpm must be >= 1", param="rate_limit_rpm")
            if k in ("scopes", "claude_aliases"):
                v = json.dumps(v)
            self.db.execute(f"UPDATE api_keys SET {k}=? WHERE id=?", (v, kid))
            updated_fields.append(k)
        self.db.event("key.update", {"id": kid, "fields": sorted(updated_fields)})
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
        owner = r["owner"] or "admin"
        if owner != "admin":
            u = self.db.one("SELECT disabled FROM users WHERE username=?", (owner,))
            if u and u["disabled"]:
                return None
        self.db.execute("UPDATE api_keys SET last_used=? WHERE id=?", (time.time(), kid))
        scopes = json.loads(r["scopes"])
        if not isinstance(scopes, dict):
            scopes = {}
        is_admin = scopes.get("admin") is True
        raw_models = scopes.get("models")
        models = [m for m in raw_models if isinstance(m, str)] if isinstance(raw_models, list) else None
        raw_mods = scopes.get("modalities")
        modalities = [m for m in raw_mods if isinstance(m, str)] if isinstance(raw_mods, list) else None
        return Principal(
            kind="key", name=r["name"], key_id=kid, via="key", is_admin=is_admin,
            role="admin" if is_admin else "user",
            models=models, modalities=modalities,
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


async def require_operator(request: Request) -> Principal:
    p = await get_principal(request)
    if not p.can_operate:
        raise APIError(403, "permission_error", "operator or admin role required")
    return p


async def require_viewer(request: Request) -> Principal:
    return await get_principal(request)
