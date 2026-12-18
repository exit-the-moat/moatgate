"""Plugin store, install/review flow, updater and voices (``/api/store``, ``/api/plugins/*``, ``/api/updates``)."""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from pydantic import BaseModel

from ..auth import Principal, get_principal, require_admin
from ..errors import APIError
from ..plugins.manifest import ID_RE

router = APIRouter(prefix="/api")


def _check_pid(pid: str) -> str:
    if not isinstance(pid, str) or not ID_RE.match(pid):
        raise APIError(400, "invalid_request_error", f"invalid plugin id: {pid!r}")
    return pid


def core(request: Request):
    return request.app.state.core


@router.get("/store")
async def store(request: Request, modality: str | None = None, q: str | None = None, fits_only: bool = False,
                p: Principal = Depends(require_admin)):
    c = core(request)
    await c.inventory_async()
    return {"index": c.store.index_status(), "data": c.store.browse(modality, q, fits_only),
            "trust_note": __import__("moatgate.store.plugin_store", fromlist=["TRUST_NOTE"]).TRUST_NOTE}


@router.post("/store/refresh")
async def store_refresh(request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    return await asyncio.to_thread(c.store.refresh)


@router.get("/store/matrix")
async def store_matrix(request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    await c.inventory_async()
    return {"data": c.store.what_runs()}


@router.get("/store/{pid}/review")
async def review(pid: str, request: Request, version: str | None = None, p: Principal = Depends(require_admin)):
    _check_pid(pid)
    return await core(request).store.review(pid, version)


class InstallBody(BaseModel):
    version: str | None = None
    approve: bool = False


@router.post("/store/{pid}/install")
async def install(pid: str, body: InstallBody, request: Request, p: Principal = Depends(require_admin)):
    _check_pid(pid)
    return await core(request).store.install(pid, body.version, body.approve, p.name)


class IndexBody(BaseModel):
    name: str
    url: str
    pubkey: str


@router.post("/store/indexes")
async def add_index(body: IndexBody, request: Request, p: Principal = Depends(require_admin)):
    try:
        core(request).store.add_extra_index(body.name, body.url, body.pubkey)
    except Exception as e:  # noqa: BLE001
        raise APIError(400, "invalid_request_error", f"index not added: {e}")
    return {"ok": True, "note": "third-party index; takes effect after a restart"}


@router.get("/plugins/{pid}/versions")
async def versions(pid: str, request: Request, p: Principal = Depends(require_admin)):
    _check_pid(pid)
    c = core(request)
    pl = c.registry.get(pid)
    return {"id": pid, "installed": c.store.installed_versions(pid),
            "active": pl.manifest.version if pl else None, "source": pl.source if pl else None}


class RollbackBody(BaseModel):
    version: str


@router.post("/plugins/{pid}/rollback")
async def rollback(pid: str, body: RollbackBody, request: Request, p: Principal = Depends(require_admin)):
    _check_pid(pid)
    return core(request).store.rollback(pid, body.version, p.name)


@router.delete("/plugins/{pid}")
async def remove(pid: str, request: Request, caches: bool = False, weights: bool = False,
                 p: Principal = Depends(require_admin)):
    _check_pid(pid)
    return core(request).store.remove(pid, caches, weights, p.name)


@router.post("/plugins/{pid}/smoke")
async def smoke_test(pid: str, request: Request, p: Principal = Depends(require_admin)):
    _check_pid(pid)
    return await core(request).store.run_smoke(pid, p.name)


@router.get("/builds")
async def list_builds(request: Request, plugin_id: str | None = None, limit: int = 40,
                      p: Principal = Depends(require_admin)):
    return {"data": core(request).builder.list_builds(plugin_id, limit)}


@router.get("/builds/{bid}")
async def get_build(bid: str, request: Request, p: Principal = Depends(require_admin)):
    return core(request).builder.get_build(bid)


# ---------------------------------------------------------------- updates
@router.get("/updates")
async def updates(request: Request, p: Principal = Depends(require_admin)):
    return core(request).updater.status()


class UpdateBody(BaseModel):
    version: str
    when: str = "now"            # now | idle
    reapply_plan: bool = True


@router.post("/updates/apply", status_code=202)
async def apply_update(body: UpdateBody, request: Request, p: Principal = Depends(require_admin)):
    if body.when not in ("now", "idle"):
        raise APIError(400, "invalid_request_error", "when must be 'now' or 'idle'")
    return await core(request).updater.request(body.version, "update", body.reapply_plan, body.when, p.name)


@router.post("/updates/rollback", status_code=202)
async def rollback_update(body: UpdateBody, request: Request, p: Principal = Depends(require_admin)):
    return await core(request).updater.request(body.version, "rollback", body.reapply_plan, body.when, p.name)


# ---------------------------------------------------------------- voices (TTS references; private, never shipped)
VOICE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
SAFE_OWNER = re.compile(r"^[a-z0-9][a-z0-9._-]{0,60}$")
MAX_VOICE_BYTES = 20_000_000


def _voice_dir(request: Request, p: Principal):
    base = core(request).settings.voices_dir.resolve()
    if p.key_id:
        folder = f"key-{p.key_id}"
    else:
        if not SAFE_OWNER.match(p.name):
            raise APIError(400, "invalid_request_error", "invalid principal name for voices")
        folder = p.name
    d = (base / folder).resolve()
    if d == base or not d.is_relative_to(base):
        raise APIError(400, "invalid_request_error", "invalid voice directory")
    return d


@router.get("/voices")
async def voices(request: Request, p: Principal = Depends(get_principal)):
    d = _voice_dir(request, p)
    out = []
    if d.is_dir():
        for meta in sorted(d.glob("*.json")):
            out.append(json.loads(meta.read_text(encoding="utf-8")))
    return {"data": out}


@router.post("/voices", status_code=201)
async def upload_voice(request: Request, file: UploadFile = File(...), transcript: str = Form(...),
                       name: str = Form(...), consent: bool = Form(False), p: Principal = Depends(require_admin)):
    """Voice cloning needs the speaker's consent (plan section 6, licence consequences): the checkbox is required."""
    if not consent:
        raise APIError(400, "invalid_request_error", "confirm that you have the speaker's consent to clone this voice")
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1 << 20)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_VOICE_BYTES:
            raise APIError(400, "invalid_request_error", "upload a WAV file under 20 MB")
        chunks.append(chunk)
    data = b"".join(chunks)
    if data[:4] != b"RIFF":
        raise APIError(400, "invalid_request_error", "upload a WAV file under 20 MB")
    slug = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:30] or "voice"
    vid = slug + "-" + uuid.uuid4().hex[:6]
    d = _voice_dir(request, p)
    d.mkdir(parents=True, exist_ok=True)
    for ext in ("wav", "txt", "json"):
        target = (d / f"{vid}.{ext}").resolve()
        if not target.is_relative_to(d):
            raise APIError(400, "invalid_request_error", "bad voice id")
    (d / f"{vid}.wav").write_bytes(data)
    (d / f"{vid}.txt").write_text(transcript, encoding="utf-8")
    meta = {"id": vid, "name": name, "bytes": len(data), "consent_confirmed_at": time.time(), "owner": p.owner_id}
    (d / f"{vid}.json").write_text(json.dumps(meta), encoding="utf-8")
    core(request).db.event("voice.upload", {"id": vid}, p.name)
    return meta


@router.delete("/voices/{vid}")
async def delete_voice(vid: str, request: Request, p: Principal = Depends(require_admin)):
    if not VOICE_ID.match(vid):
        raise APIError(400, "invalid_request_error", "bad voice id")
    d = _voice_dir(request, p)
    for ext in ("wav", "txt", "json"):
        target = (d / f"{vid}.{ext}").resolve()
        if target.is_relative_to(d):
            target.unlink(missing_ok=True)
    return {"ok": True}
