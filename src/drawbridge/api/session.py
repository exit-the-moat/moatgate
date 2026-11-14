"""UI login/logout, the current principal, and API key management (``/api/auth/*``, ``/api/keys``)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from ..auth import SESSION_COOKIE, SESSION_TTL_S, Principal, get_principal, require_admin
from ..errors import APIError

router = APIRouter(prefix="/api")


class LoginBody(BaseModel):
    password: str


@router.post("/auth/login")
async def login(body: LoginBody, request: Request, response: Response):
    store = request.app.state.auth
    if not store.check_password(body.password):
        request.app.state.db.event("auth.login_failed", {})
        raise APIError(401, "authentication_error", "wrong password")
    tok = store.new_session()
    response.set_cookie(SESSION_COOKIE, tok, max_age=SESSION_TTL_S, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https", path="/")
    request.app.state.db.event("auth.login", {}, "admin")
    return {"ok": True, "csrf_header": "x-drawbridge-csrf"}


@router.post("/auth/logout")
async def logout(request: Request, response: Response):
    tok = request.cookies.get(SESSION_COOKIE)
    if tok:
        request.app.state.auth.end_session(tok)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/auth/me")
async def me(p: Principal = Depends(get_principal)):
    return {"kind": p.kind, "name": p.name, "is_admin": p.is_admin, "via": p.via, "key_id": p.key_id}


class PasswordBody(BaseModel):
    password: str = Field(min_length=8)


@router.post("/auth/password")
async def change_password(body: PasswordBody, request: Request, p: Principal = Depends(require_admin)):
    request.app.state.auth.set_password(body.password)
    request.app.state.db.event("auth.password_changed", {}, p.name)
    return {"ok": True}


class KeyBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    owner: str = "admin"
    # scopes: {"admin": bool, "models": [fnmatch patterns] | null, "modalities": [..] | null}
    scopes: dict[str, Any] = Field(default_factory=dict)
    # claude-* aliases: off by default (plan decision 14); {"enabled": bool, "map": {"claude-*": "qwen38"}}
    claude_aliases: dict[str, Any] = Field(default_factory=lambda: {"enabled": False, "map": {}})
    rate_limit_rpm: int | None = Field(default=None, ge=1)
    expires: float | None = None


class KeyPatch(BaseModel):
    name: str | None = None
    scopes: dict[str, Any] | None = None
    claude_aliases: dict[str, Any] | None = None
    rate_limit_rpm: int | None = None
    expires: float | None = None


@router.get("/keys")
async def list_keys(request: Request, p: Principal = Depends(require_admin)):
    return {"data": request.app.state.auth.list_keys()}


@router.post("/keys", status_code=201)
async def create_key(body: KeyBody, request: Request, p: Principal = Depends(require_admin)):
    key, info = request.app.state.auth.create_key(body.name, body.owner, body.scopes, body.claude_aliases,
                                                   body.rate_limit_rpm, body.expires)
    return {"key": key, "shown_once": True, **info}


@router.patch("/keys/{kid}")
async def patch_key(kid: str, body: KeyPatch, request: Request, p: Principal = Depends(require_admin)):
    try:
        return request.app.state.auth.update_key(kid, **body.model_dump())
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
