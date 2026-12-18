"""UI login/logout, the current principal, and API key management (``/api/auth/*``, ``/api/keys``)."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from ..auth import SESSION_COOKIE, SESSION_TTL_S, Principal, get_principal, require_admin
from ..errors import APIError

log = logging.getLogger("moatgate.session")
router = APIRouter(prefix="/api")

ModalityLiteral = Literal["chat", "tts", "stt", "image", "video", "music", "embed", "rerank", "classify", "other"]


def _is_trusted_proxy(host: str | None, spec: str) -> bool:
    if not host or not spec:
        return False
    tokens = [t.strip() for t in spec.split(",") if t.strip()]
    if "*" in tokens:
        return True
    try:
        addr = ipaddress.ip_address(host.strip())
    except ValueError:
        return host.strip() in tokens
    for tok in tokens:
        try:
            if "/" in tok:
                if addr in ipaddress.ip_network(tok, strict=False):
                    return True
            elif addr == ipaddress.ip_address(tok):
                return True
        except ValueError:
            continue
    return False


def _xff_resolved_ip(xff: str, trusted: str) -> str | None:
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    if not parts:
        return None
    for hop in reversed(parts):
        if not _is_trusted_proxy(hop, trusted):
            return hop
    return parts[0]


def _warn_untrusted_xff_once(request: Request, direct: str | None, trusted: str) -> None:
    xff = request.headers.get("x-forwarded-for", "")
    xfp = request.headers.get("x-forwarded-proto", "")
    if not xff and not xfp:
        return
    # Uvicorn's ProxyHeadersMiddleware rewrites request.client.host (and request.url.scheme)
    # when the peer is in MOATGATE_TRUSTED_PROXIES, while leaving the X-Forwarded-* headers
    # intact. Avoid logging a spurious warning when uvicorn already honored them.
    if direct and xff:
        xff_parts = [p.strip() for p in xff.split(",") if p.strip()]
        xff_first = xff_parts[0] if xff_parts else None
        xff_resolved = _xff_resolved_ip(xff, trusted)
        proto = xfp.split(",")[0].strip().lower() if xfp else ""
        proto_already_honored = (not proto) or (proto == request.url.scheme.lower())
        if direct in (xff_first, xff_resolved) and proto_already_honored:
            return
    if getattr(request.app.state, "_warned_untrusted_xff", False):
        return
    request.app.state._warned_untrusted_xff = True
    log.warning(
        "ignoring X-Forwarded-For/X-Forwarded-Proto from untrusted peer %s "
        "(MOATGATE_TRUSTED_PROXIES=%r); add your reverse proxy or container bridge CIDR "
        "to MOATGATE_TRUSTED_PROXIES if Moatgate is behind a reverse proxy",
        direct or "unknown",
        trusted,
    )


def _client_ip(request: Request) -> str:
    direct = request.client.host if request.client else "unknown"
    settings = getattr(request.app.state, "settings", None)
    trusted = getattr(settings, "trusted_proxies", "127.0.0.1") if settings else "127.0.0.1"
    if _is_trusted_proxy(direct, trusted):
        xff = request.headers.get("x-forwarded-for", "")
        resolved = _xff_resolved_ip(xff, trusted)
        if resolved:
            return resolved
    else:
        _warn_untrusted_xff_once(request, direct, trusted)
    return direct


def _cookie_secure(request: Request) -> bool:
    settings = getattr(request.app.state, "settings", None)
    mode = (getattr(settings, "cookie_secure", "auto") if settings else "auto").strip().lower()
    if mode in ("1", "true", "yes", "on"):
        return True
    if mode in ("0", "false", "no", "off"):
        return False
    if request.url.scheme == "https":
        return True
    direct = request.client.host if request.client else None
    trusted = getattr(settings, "trusted_proxies", "127.0.0.1") if settings else "127.0.0.1"
    if _is_trusted_proxy(direct, trusted):
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if proto == "https":
            return True
    else:
        _warn_untrusted_xff_once(request, direct, trusted)
    return False


class LoginBody(BaseModel):
    password: str
    username: str = "admin"
    totp_code: str | None = None


@router.post("/auth/login")
async def login(body: LoginBody, request: Request, response: Response):
    store = request.app.state.auth
    client_ip = _client_ip(request)
    uname_key = body.username if len(body.username) <= 64 else hashlib.sha256(body.username.encode("utf-8")).hexdigest()
    ip_user_bucket = f"login:ip:{client_ip}:{uname_key}"
    ip_bucket = f"login:ip_all:{client_ip}"
    store.check_auth_throttle(ip_user_bucket)
    store.check_auth_throttle(ip_bucket, multiplier=3)
    role = await asyncio.to_thread(store.check_password, body.password, username=body.username)
    if not role:
        store.record_auth_failure(ip_user_bucket, ip_bucket)
        request.app.state.db.event("auth.login_failed", {"username": body.username})
        raise APIError(401, "authentication_error", "wrong username or password")
    st = store.totp_status(body.username)
    if st["enabled"]:
        if not body.totp_code or not body.totp_code.strip():
            raise APIError(
                401,
                "totp_required",
                "Authenticator (TOTP) or recovery code required",
                extra={"totp_required": True},
            )
        if not store.verify_user_totp(body.username, body.totp_code):
            store.record_auth_failure(ip_user_bucket, ip_bucket)
            request.app.state.db.event("auth.totp_failed", {"username": body.username})
            raise APIError(401, "authentication_error", "invalid authenticator or recovery code")
    store.clear_auth_failures(ip_user_bucket)
    tok = store.new_session(body.username)
    response.set_cookie(SESSION_COOKIE, tok, max_age=SESSION_TTL_S, httponly=True, samesite="strict",
                        secure=_cookie_secure(request), path="/")
    request.app.state.db.event("auth.login", {"role": role, "totp": st["enabled"]}, body.username)
    return {"ok": True, "username": body.username, "role": role, "totp_enabled": st["enabled"],
            "csrf_header": "x-moatgate-csrf"}


@router.post("/auth/logout")
async def logout(request: Request, response: Response):
    tok = request.cookies.get(SESSION_COOKIE)
    if tok:
        request.app.state.auth.end_session(tok)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/auth/me")
async def me(request: Request, p: Principal = Depends(get_principal)):
    st = request.app.state.auth.totp_status(p.name) if p.via == "session" else {"enabled": False}
    return {"kind": p.kind, "name": p.name, "role": p.role, "is_admin": p.is_admin,
            "via": p.via, "key_id": p.key_id, "totp_enabled": st["enabled"]}


class TotpEnableBody(BaseModel):
    code: str = Field(min_length=6, max_length=16)


class TotpDisableBody(BaseModel):
    password: str
    code: str = Field(min_length=6, max_length=16)


@router.get("/auth/totp")
async def totp_status(request: Request, p: Principal = Depends(get_principal)):
    if p.via != "session":
        return {"enabled": False, "has_pending": False, "recovery_remaining": 0}
    return request.app.state.auth.totp_status(p.name)


@router.post("/auth/totp/setup")
async def totp_setup(request: Request, p: Principal = Depends(get_principal)):
    if p.via != "session":
        raise APIError(400, "invalid_request_error", "TOTP setup requires a user session (sign in with username/password)")
    return request.app.state.auth.totp_begin_setup(p.name)


@router.post("/auth/totp/enable")
async def totp_enable(body: TotpEnableBody, request: Request, p: Principal = Depends(get_principal)):
    if p.via != "session":
        raise APIError(400, "invalid_request_error", "TOTP setup requires a user session")
    store = request.app.state.auth
    bucket = f"totp:{p.name}"
    store.check_auth_throttle(bucket)
    try:
        res = store.totp_confirm_enable(p.name, body.code)
        store.clear_auth_failures(bucket)
        return res
    except APIError:
        store.record_auth_failure(bucket)
        raise


@router.post("/auth/totp/disable")
async def totp_disable(body: TotpDisableBody, request: Request, p: Principal = Depends(get_principal)):
    if p.via != "session":
        raise APIError(400, "invalid_request_error", "TOTP disable requires a user session")
    store = request.app.state.auth
    bucket = f"totp:{p.name}"
    store.check_auth_throttle(bucket)
    try:
        res = await asyncio.to_thread(store.totp_disable, p.name, body.password, body.code)
        store.clear_auth_failures(bucket)
        return res
    except APIError:
        store.record_auth_failure(bucket)
        raise


@router.delete("/users/{username}/totp")
async def admin_reset_totp(username: str, request: Request, p: Principal = Depends(require_admin)):
    return request.app.state.auth.totp_admin_reset(username, actor=p.name)


def _check_hosted_service_guardrail(request: Request, target_owner: str = "admin",
                                     scopes: dict[str, Any] | None = None) -> None:
    """Enforce hosted-service notice 428 guardrail when any restricted plugin is shared beyond admin."""
    core = getattr(request.app.state, "core", None)
    if not core:
        return
    scopes = scopes or {}
    is_shared_scope = target_owner != "admin" or scopes.get("admin") is not True
    if not is_shared_scope:
        return
    import fnmatch
    allowed_models = scopes.get("models")
    allowed_mods = scopes.get("modalities")
    unacked = []
    for pl in sorted(core.registry.plugins.values(), key=lambda x: x.id):
        if pl.manifest.licence.hosted_service != "notice":
            continue
        if allowed_mods is not None and pl.manifest.modality not in allowed_mods:
            continue
        if allowed_models is not None:
            pl_models = set(pl.manifest.model_names)
            if not any(any(fnmatch.fnmatchcase(m, pat) for pat in allowed_models) for m in pl_models):
                continue
        row = core.db.one("SELECT only_me, operator_terms_accepted FROM licence_notices WHERE plugin_id=?", (pl.id,))
        if row and row["operator_terms_accepted"]:
            continue
        unacked.append(pl)
    if unacked:
        first = unacked[0]
        ids = [p.id for p in unacked]
        names = ", ".join(p.manifest.display_name for p in unacked)
        raise APIError(
            428,
            "precondition_required",
            f"{names} carry a hosted-service notice: review and accept operator terms before "
            f"sharing with other users or non-admin API keys (POST /api/licences/{first.id}/acknowledge).",
            extra={"plugin": first.id, "plugins": ids, "licence": first.manifest.licence.model_dump()},
        )


class PasswordBody(BaseModel):
    current_password: str = Field(min_length=1)
    password: str = Field(min_length=8)


@router.post("/auth/password")
async def change_password(body: PasswordBody, request: Request, p: Principal = Depends(get_principal)):
    if p.via != "session":
        raise APIError(403, "permission_error", "password change requires a user session (API keys cannot change passwords)")
    store = request.app.state.auth
    client_ip = _client_ip(request)
    uname_key = p.name if len(p.name) <= 64 else hashlib.sha256(p.name.encode("utf-8")).hexdigest()
    user_bucket = f"password:{uname_key}"
    ip_user_bucket = f"login:ip:{client_ip}:{uname_key}"
    store.check_auth_throttle(user_bucket, ip_user_bucket)
    if not await asyncio.to_thread(store.check_password, body.current_password, username=p.name):
        store.record_auth_failure(user_bucket, ip_user_bucket)
        request.app.state.db.event("auth.password_change_failed", {"username": p.name}, p.name)
        raise APIError(401, "authentication_error", "current password is incorrect")
    store.clear_auth_failures(user_bucket, ip_user_bucket)
    await asyncio.to_thread(store.set_password, body.password, username=p.name)
    request.app.state.db.event("auth.password_changed", {"username": p.name}, p.name)
    return {"ok": True}


class Scopes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    admin: StrictBool = False
    models: list[StrictStr] | None = None
    modalities: list[ModalityLiteral] | None = None
    model_extensions: StrictBool | None = None


class KeyBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    owner: str = "admin"
    # scopes: {"admin": bool, "models": [fnmatch patterns] | null, "modalities": [..] | null}
    scopes: Scopes = Field(default_factory=Scopes)
    # claude-* aliases: off by default (plan decision 14); {"enabled": bool, "map": {"claude-*": "qwen38"}}
    claude_aliases: dict[str, Any] = Field(default_factory=lambda: {"enabled": False, "map": {}})
    rate_limit_rpm: int | None = Field(default=None, ge=1)
    expires: float | None = None


class KeyPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    scopes: Scopes | None = None
    claude_aliases: dict[str, Any] | None = None
    rate_limit_rpm: int | None = Field(default=None, ge=1)
    expires: float | None = None


@router.get("/keys")
async def list_keys(request: Request, p: Principal = Depends(require_admin)):
    return {"data": request.app.state.auth.list_keys()}


@router.post("/keys", status_code=201)
async def create_key(body: KeyBody, request: Request, p: Principal = Depends(require_admin)):
    scopes_dict = body.scopes.model_dump(exclude_unset=True)
    _check_hosted_service_guardrail(request, body.owner, scopes_dict)
    key, info = request.app.state.auth.create_key(body.name, body.owner, scopes_dict, body.claude_aliases,
                                                   body.rate_limit_rpm, body.expires)
    return {"key": key, "shown_once": True, **info}


@router.patch("/keys/{kid}")
async def patch_key(kid: str, body: KeyPatch, request: Request, p: Principal = Depends(require_admin)):
    store = request.app.state.auth
    try:
        existing = store.key_info(kid)
    except KeyError:
        raise APIError(404, "not_found_error", f"key '{kid}' not found")
    patch_data = body.model_dump(exclude_unset=True)
    if "scopes" in patch_data and patch_data["scopes"] is not None:
        patch_data["scopes"] = body.scopes.model_dump(exclude_unset=True) if body.scopes is not None else {}
        _check_hosted_service_guardrail(request, existing["owner"], patch_data["scopes"])
    try:
        return store.update_key(kid, **patch_data)
    except KeyError:
        raise APIError(404, "not_found_error", f"key '{kid}' not found")


@router.delete("/keys/{kid}")
async def revoke_key(kid: str, request: Request, p: Principal = Depends(require_admin)):
    if p.key_id == kid:
        raise APIError(400, "invalid_request_error", "a key can't revoke itself")
    request.app.state.auth.revoke_key(kid)
    return {"ok": True}


@router.get("/events")
async def events(request: Request, limit: int = 100, p: Principal = Depends(require_admin)):
    import json
    rows = request.app.state.db.all("SELECT * FROM events ORDER BY id DESC LIMIT ?", (min(limit, 1000),))
    return {"data": [{"id": r["id"], "ts": r["ts"], "kind": r["kind"], "principal": r["principal"],
                      "detail": json.loads(r["detail"])} for r in rows]}


# ---------------------------------------------------------------- users & OIDC & licence notices
class UserCreateBody(BaseModel):
    username: str = Field(min_length=2, max_length=60, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    password: str = Field(min_length=8)
    role: str = "user"
    email: str = ""


class UserPatchBody(BaseModel):
    role: str | None = None
    password: str | None = Field(default=None, min_length=8)
    email: str | None = None
    disabled: bool | None = None


@router.get("/users")
async def list_users(request: Request, p: Principal = Depends(require_admin)):
    return {"data": request.app.state.auth.list_users()}


@router.post("/users", status_code=201)
async def create_user(body: UserCreateBody, request: Request, p: Principal = Depends(require_admin)):
    if body.role != "admin":
        _check_hosted_service_guardrail(request, body.username, {"admin": False})
    return request.app.state.auth.create_user(body.username, body.password, body.role, body.email)


@router.patch("/users/{username}")
async def patch_user(username: str, body: UserPatchBody, request: Request, p: Principal = Depends(require_admin)):
    if body.role is not None and body.role != "admin":
        _check_hosted_service_guardrail(request, username, {"admin": False})
    return request.app.state.auth.update_user(username, **body.model_dump(exclude_unset=True))


@router.delete("/users/{username}")
async def remove_user(username: str, request: Request, p: Principal = Depends(require_admin)):
    request.app.state.auth.delete_user(username)
    return {"ok": True}


class OidcBody(BaseModel):
    enabled: bool | None = None
    issuer_url: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    redirect_uri: str | None = None
    default_role: str | None = None
    scopes: str | None = None


@router.get("/auth/oidc")
async def get_oidc(request: Request, p: Principal = Depends(require_admin)):
    return request.app.state.auth.get_oidc_config()


@router.put("/auth/oidc")
async def put_oidc(body: OidcBody, request: Request, p: Principal = Depends(require_admin)):
    return request.app.state.auth.set_oidc_config(body.model_dump())


class LicenceAckBody(BaseModel):
    only_me: bool = True
    operator_terms_accepted: bool = False


@router.get("/licences")
async def list_licences(request: Request, p: Principal = Depends(require_admin)):
    import time
    core = getattr(request.app.state, "core", None)
    db = request.app.state.db
    notices = {r["plugin_id"]: dict(r) for r in db.all("SELECT * FROM licence_notices ORDER BY plugin_id")}
    if core:
        for pid, pl in sorted(core.registry.plugins.items()):
            if pid not in notices:
                m = pl.manifest
                notices[pid] = {
                    "plugin_id": pid,
                    "version": m.version,
                    "licence_name": m.licence.spdx,
                    "hosted_service": m.licence.hosted_service,
                    "osi": int(bool(m.licence.osi)),
                    "attribution": int(bool(m.licence.attribution)),
                    "ai_disclosure": int(bool(m.licence.ai_disclosure)),
                    "only_me": 1,
                    "operator_terms_accepted": 0,
                    "notice_path": "",
                    "reviewed_by": None,
                    "reviewed_at": None,
                }
        archived = []
        if core.settings.licences_dir.is_dir():
            for d in sorted(core.settings.licences_dir.iterdir()):
                if d.is_dir():
                    archived.append({"repo": d.name, "files": sorted(f.name for f in d.iterdir() if f.is_file())})
        return {"notices": list(notices.values()), "archived": archived, "ts": time.time()}
    return {"notices": list(notices.values()), "archived": []}


@router.post("/licences/{pid}/acknowledge")
async def acknowledge_licence(pid: str, body: LicenceAckBody, request: Request, p: Principal = Depends(require_admin)):
    import time
    core = getattr(request.app.state, "core", None)
    pl = core.registry.get(pid) if core else None
    if not pl:
        raise APIError(404, "not_found_error", f"plugin '{pid}' not found")
    if not body.only_me and pl.manifest.licence.hosted_service == "notice" and not body.operator_terms_accepted:
        raise APIError(428, "precondition_required",
                         f"{pid} requires accepting hosted-service operator terms before sharing beyond admin")
    m = pl.manifest
    request.app.state.db.execute(
        "INSERT OR REPLACE INTO licence_notices(plugin_id,version,licence_name,hosted_service,osi,"
        "attribution,ai_disclosure,only_me,operator_terms_accepted,notice_path,reviewed_by,reviewed_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, m.version, m.licence.spdx, m.licence.hosted_service, int(bool(m.licence.osi)),
         int(bool(m.licence.attribution)), int(bool(m.licence.ai_disclosure)), int(body.only_me),
         int(body.operator_terms_accepted), "", p.name, time.time()),
    )
    request.app.state.db.event("licence.acknowledge", {"plugin": pid, "only_me": body.only_me,
                                                       "operator_terms_accepted": body.operator_terms_accepted},
                               p.name)
    row = request.app.state.db.one("SELECT * FROM licence_notices WHERE plugin_id=?", (pid,))
    return dict(row) if row else {"plugin_id": pid, "only_me": int(body.only_me)}
