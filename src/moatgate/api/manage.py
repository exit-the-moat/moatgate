"""Management API (``/api/*``) used by the web UI; everything the UI does is an API call (plan section 5)."""

from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..auth import Principal, get_principal, require_admin
from ..control.controller import PlanError
from ..control.plans import Plan, suggested_presets
from ..errors import APIError
from .sse import queue_stream, sse, sse_event

router = APIRouter(prefix="/api")


def core(request: Request):
    return request.app.state.core


# ---------------------------------------------------------------- overview
@router.get("/state")
async def state(request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    ctl = c.controller
    inv = await c.inventory_async()
    return {
        "fake": c.settings.fake,
        "inventory": inv.to_dict(),
        "instances": [i.to_dict() for i in ctl.actual.values()],
        "current_plan": ctl.current_plan.model_dump() if ctl.current_plan else None,
        "last_plan": ctl.last_plan.model_dump() if ctl.last_plan else None,
        "switch": ctl.current_switch.to_dict() if ctl.current_switch else None,
        "plugins": [pl.summary() for pl in c.registry.plugins.values()],
        "plugin_errors": c.registry.errors,
    }


@router.get("/state/me")
async def state_me(request: Request, p: Principal = Depends(get_principal)):
    """Minimal safe state view for non-admin authenticated UI users (Playground / Outputs)."""
    c = core(request)
    ctl = c.controller
    instances = []
    for i in ctl.actual.values():
        allowed = [n for n in i.model_names if p.allows_model(n, i.plugin.manifest.modality)]
        if not allowed:
            continue
        instances.append({
            "key": i.key, "plugin": i.plugin.id, "display_name": i.plugin.manifest.display_name,
            "modality": i.plugin.manifest.modality, "topology": i.topology.name, "cards": i.cards,
            "state": i.state, "phase": i.phase, "progress": round(i.progress, 3), "detail": "",
            "model_names": allowed, "api": i.plugin.manifest.api,
            "inflight": i.inflight, "waiting": i.waiting,
            "max_concurrency": i.topology.max_concurrency, "context": i.topology.context,
        })
    plugins = []
    for pl in c.registry.plugins.values():
        allowed = [n for n in pl.manifest.model_names if p.allows_model(n, pl.manifest.modality)]
        if not allowed:
            continue
        s = pl.summary()
        s["model_names"] = allowed
        s.pop("path", None)
        plugins.append(s)
    return {
        "fake": c.settings.fake,
        "inventory": {"cards": [], "links": [], "host_cpu_threads": 0, "host_ram_gb": 0,
                      "fake": c.settings.fake, "source": "", "warnings": [], "linked_groups": []},
        "instances": instances,
        "current_plan": None,
        "last_plan": None,
        "switch": None,
        "plugins": plugins,
        "plugin_errors": [],
    }


@router.get("/inventory")
async def inventory(request: Request, p: Principal = Depends(require_admin)):
    return (await core(request).inventory_async()).to_dict()


class InventoryOverride(BaseModel):
    links: list[list[int]] | None = None
    disabled: list[int] = Field(default_factory=list)


@router.put("/inventory/override")
async def set_override(body: InventoryOverride, request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    inv = await c.inventory_async()
    valid_cards = {card.index for card in inv.cards}
    patch = body.model_dump(exclude_unset=True)
    if "links" in patch and patch["links"] is not None:
        cleaned_links: list[list[int]] = []
        for pair in patch["links"]:
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or isinstance(pair[0], bool)
                or isinstance(pair[1], bool)
                or not isinstance(pair[0], int)
                or not isinstance(pair[1], int)
            ):
                raise APIError(400, "invalid_request_error",
                               "each link in 'links' must be a 2-element list of card indices [a, b]", param="links")
            a, b = pair[0], pair[1]
            if a == b:
                raise APIError(400, "invalid_request_error",
                               f"link [{a}, {b}] must connect two distinct cards", param="links")
            if valid_cards and (a not in valid_cards or b not in valid_cards):
                raise APIError(400, "invalid_request_error",
                               f"link [{a}, {b}] references unknown card(s); valid cards: {sorted(valid_cards)}",
                               param="links")
            cleaned_links.append([a, b])
        patch["links"] = cleaned_links
    if "disabled" in patch and patch["disabled"] is not None:
        cleaned_dis: list[int] = []
        for cid in patch["disabled"]:
            if isinstance(cid, bool) or not isinstance(cid, int):
                raise APIError(400, "invalid_request_error",
                               "disabled must contain integer card indices", param="disabled")
            if valid_cards and cid not in valid_cards:
                raise APIError(400, "invalid_request_error",
                               f"disabled card {cid} does not exist; valid cards: {sorted(valid_cards)}",
                               param="disabled")
            if cid not in cleaned_dis:
                cleaned_dis.append(cid)
        patch["disabled"] = cleaned_dis

    existing_raw = c.db.get_meta("inventory_override")
    try:
        existing = json.loads(existing_raw) if existing_raw else {}
        if not isinstance(existing, dict):
            existing = {}
    except ValueError:
        existing = {}
    o = dict(existing)
    for k, v in patch.items():
        if v is not None:
            o[k] = v
    c.db.set_meta("inventory_override", json.dumps(o))
    c.db.event("inventory.override", o, p.name)
    return (await c.refresh_inventory_async()).to_dict()


@router.delete("/inventory/override")
async def clear_override(request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    c.db.execute("DELETE FROM meta WHERE key='inventory_override'")
    return (await c.refresh_inventory_async()).to_dict()


# ---------------------------------------------------------------- plugins (installed / local)
@router.get("/plugins")
async def plugins(request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    return {"data": [pl.summary() for pl in c.registry.plugins.values()], "errors": c.registry.errors}


@router.post("/plugins/rescan")
async def rescan(request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    c.registry.scan()
    return {"data": [pl.summary() for pl in c.registry.plugins.values()], "errors": c.registry.errors}


# ---------------------------------------------------------------- plans / presets
@router.get("/plans")
async def list_plans(request: Request, p: Principal = Depends(require_admin)):
    return {"data": [x.model_dump() for x in core(request).plans.list()]}


@router.post("/plans", status_code=201)
async def save_plan(plan: Plan, request: Request, p: Principal = Depends(require_admin)):
    plan.id = None
    saved = core(request).plans.save(plan)
    return saved.model_dump()


@router.put("/plans/{pid}")
async def update_plan(pid: str, plan: Plan, request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    if not c.plans.get(pid):
        raise APIError(404, "not_found_error", f"plan '{pid}' not found")
    plan.id = pid
    return c.plans.save(plan).model_dump()


@router.delete("/plans/{pid}")
async def delete_plan(pid: str, request: Request, p: Principal = Depends(require_admin)):
    core(request).plans.delete(pid)
    return {"ok": True}


@router.post("/plans/validate")
async def validate(plan: Plan, request: Request, p: Principal = Depends(require_admin)):
    return core(request).controller.validate(plan).model_dump()


async def _apply(request: Request, plan: Plan, p: Principal):
    c = core(request)
    try:
        sw = await c.controller.apply(plan, p.name)
    except PlanError as e:
        raise APIError(400, "invalid_request_error", "plan is not valid: " + "; ".join(e.validation.errors),
                       extra={"validation": e.validation.model_dump()})
    except RuntimeError as e:
        raise APIError(409, "invalid_request_error", str(e))
    return sw.to_dict()


@router.post("/plans/{pid}/apply", status_code=202)
async def apply_saved(pid: str, request: Request, p: Principal = Depends(require_admin)):
    plan = core(request).plans.get(pid)
    if not plan:
        raise APIError(404, "not_found_error", f"plan '{pid}' not found")
    return await _apply(request, plan, p)


@router.post("/apply", status_code=202)
async def apply_unsaved(plan: Plan, request: Request, p: Principal = Depends(require_admin)):
    return await _apply(request, plan, p)


# ---------------------------------------------------------------- switches
@router.get("/switches")
async def switches(request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    rows = c.db.all("SELECT body FROM switches ORDER BY created DESC LIMIT 20")
    live = [s.to_dict() for s in c.controller.switches.values() if s.state == "running"]
    return {"data": live + [json.loads(r["body"]) for r in rows]}


def _switch(request: Request, sid: str):
    sw = core(request).controller.switches.get(sid)
    if not sw:
        r = core(request).db.one("SELECT body FROM switches WHERE id=?", (sid,))
        if r:
            return None, json.loads(r["body"])
        raise APIError(404, "not_found_error", f"switch '{sid}' not found")
    return sw, sw.to_dict()


@router.get("/switches/{sid}")
async def get_switch(sid: str, request: Request, p: Principal = Depends(require_admin)):
    return _switch(request, sid)[1]


@router.post("/switches/{sid}/cancel")
async def cancel_switch(sid: str, request: Request, p: Principal = Depends(require_admin)):
    if not core(request).controller.cancel(sid):
        raise APIError(409, "invalid_request_error", "switch is not running")
    return {"ok": True}


@router.get("/switches/{sid}/events")
async def switch_events(sid: str, request: Request, p: Principal = Depends(require_admin)):
    """SSE: one `switch` event per change, a final one when the switch ends."""
    sw, snap = _switch(request, sid)

    async def gen():
        yield sse_event(snap, "switch")
        if sw is None or sw.state != "running":
            return
        q = sw.subscribe()
        try:
            async for item in queue_stream(q, 10.0, stop=lambda s: s["state"] != "running"):
                if await request.is_disconnected():
                    return
                yield ": ping\n\n" if item is None else sse_event(item, "switch")
        finally:
            sw.unsubscribe(q)

    return sse(gen())


# ---------------------------------------------------------------- instances
def _inst(request: Request, key: str):
    i = core(request).controller.actual.get(key)
    if not i:
        raise APIError(404, "not_found_error", f"instance '{key}' is not running")
    return i


@router.get("/instances")
async def instances(request: Request, p: Principal = Depends(require_admin)):
    return {"data": [i.to_dict() for i in core(request).controller.actual.values()]}


@router.get("/instances/{key}/logs")
async def instance_logs(key: str, request: Request, follow: bool = False, lines: int = 200,
                        p: Principal = Depends(require_admin)):
    i = _inst(request, key)
    tail = list(i.tail)[-lines:]
    if not follow:
        return {"key": key, "lines": tail, "log_file": str(i.log_path) if i.log_path else None}

    async def gen():
        for line in tail:
            yield sse_event({"line": line}, "log")
        q = i.subscribe()
        try:
            async for item in queue_stream(q, 15.0):
                if await request.is_disconnected():
                    return
                yield ": ping\n\n" if item is None else sse_event({"line": item}, "log")
        finally:
            i.unsubscribe(q)

    return sse(gen())


class ResetBody(BaseModel):
    cards: list[int]


@router.post("/cards/reset")
async def reset_cards(body: ResetBody, request: Request, p: Principal = Depends(require_admin)):
    """Admin reset with the same safety rules: the whole linked group, never while a workload runs on it."""
    c = core(request)
    inv = await c.inventory_async()
    group = sorted({g for x in body.cards for g in inv.reset_group(x)})
    busy = [k for k, i in c.controller.actual.items() if set(i.cards) & set(group)]
    if busy or c.controller.busy:
        raise APIError(409, "invalid_request_error", f"cards {group} are in use ({', '.join(busy) or 'a switch'}); "
                                                     "apply a plan without them first")
    ok, out = await c.supervisor.reset(group)
    c.db.event("cards.reset.manual", {"cards": group, "ok": ok}, p.name)
    return {"ok": ok, "cards": group, "output": out}


# ---------------------------------------------------------------- models and downloads
@router.get("/models")
async def models(request: Request, p: Principal = Depends(require_admin)):
    """Everything: declared weights + their download/licence state, and every model name with its serving state."""
    c = core(request)
    names = []
    for pl in c.registry.plugins.values():
        for n in pl.manifest.model_names:
            insts = c.controller.instances_for_model(n)
            st = c.db.one("SELECT body FROM model_settings WHERE name=?", (n,))
            names.append({"name": n, "plugin": pl.id, "modality": pl.manifest.modality,
                          "display_name": pl.manifest.display_name,
                          "state": "ready" if any(i.state == "ready" for i in insts) else
                          (insts[0].state if insts else "not_loaded"),
                          "instances": [i.key for i in insts], "created": c.registry.created(n),
                          "settings": json.loads(st["body"]) if st else {},
                          "weights_ready": any(c.downloads.weights_ready(pl.id, t.name)[0]
                                               for t in pl.manifest.topologies_serving(n))})
    return {"weights": c.downloads.declared(), "names": names, "hf_token_set": c.downloads.token_set(),
            "disk": _disk(c.settings.models_dir)}


def _disk(path) -> dict:
    import shutil
    from pathlib import Path
    try:
        p = Path(path)
        while not p.exists() and p.parent != p:
            p = p.parent
        p = p.resolve()
        u = shutil.disk_usage(p)
        return {"total": u.total, "used": u.used, "free": u.free, "warn": u.used / u.total > 0.85, "path": str(p)}
    except OSError:
        return {}


class DownloadBody(BaseModel):
    repo: str
    revision: str = "main"
    accept_licence: bool = False


@router.post("/downloads", status_code=202)
async def start_download(body: DownloadBody, request: Request, p: Principal = Depends(require_admin)):
    return await core(request).downloads.start(body.repo, body.revision, body.accept_licence, p.name)


@router.post("/downloads/quantize", status_code=202)
async def quantize_download(body: DownloadBody, request: Request, p: Principal = Depends(require_admin)):
    return await core(request).downloads.quantize(body.repo, body.revision, p.name)


@router.post("/downloads/cancel")
async def cancel_download(body: DownloadBody, request: Request, p: Principal = Depends(require_admin)):
    return {"cancelled": core(request).downloads.cancel(body.repo, body.revision)}


@router.post("/downloads/delete")
async def delete_download(body: DownloadBody, request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    in_use = any(
        w.repo == body.repo and w.revision == body.revision
        for i in c.controller.actual.values()
        for w in i.plugin.manifest.models
    )
    if not in_use and c.controller.busy and c.controller.current_switch is not None:
        for a in c.controller.current_switch.plan.assignments:
            pl = c.registry.get(a.plugin)
            if pl and any(w.repo == body.repo and w.revision == body.revision for w in pl.manifest.models):
                in_use = True
                break
    c.downloads.delete(body.repo, body.revision, in_use)
    return {"ok": True}


class TokenBody(BaseModel):
    token: str | None = None


@router.put("/secrets/hf-token")
async def set_hf_token(body: TokenBody, request: Request, p: Principal = Depends(require_admin)):
    core(request).downloads.set_token(body.token)
    return {"set": core(request).downloads.token_set()}  # write-only: the token is never returned


@router.get("/secrets/hf-token")
async def hf_token_state(request: Request, p: Principal = Depends(require_admin)):
    return {"set": core(request).downloads.token_set()}


class ModelSettings(BaseModel):
    load_on_demand: bool = False           # plan decision 4: per-model opt-in, default reject
    sampling_policy_openai: str = "reject"  # reject | clamp (force greedy + warning header)
    sampling_policy_anthropic: str = "clamp"
    allowed_for: str | None = None          # None (unrestricted by setting) | local | organisation | anyone


@router.put("/models/{name}/settings")
async def set_model_settings(name: str, body: ModelSettings, request: Request, p: Principal = Depends(require_admin)):
    c = core(request)
    pl = c.registry.by_model(name)
    if not pl:
        raise APIError(404, "not_found_error", f"model '{name}' not found")
    for f, allowed in (("sampling_policy_openai", ("reject", "clamp")), ("sampling_policy_anthropic",
                                                                           ("reject", "clamp"))):
        if getattr(body, f) not in allowed:
            raise APIError(400, "invalid_request_error", f"{f} must be one of {allowed}")
    if body.allowed_for is not None and body.allowed_for not in ("local", "organisation", "anyone"):
        raise APIError(400, "invalid_request_error", "allowed_for must be one of ('local', 'organisation', 'anyone')")
    if body.allowed_for and body.allowed_for != "local" and pl.manifest.licence.hosted_service == "notice":
        n_row = c.db.one("SELECT operator_terms_accepted FROM licence_notices WHERE plugin_id=?", (pl.id,))
        if not (n_row and n_row["operator_terms_accepted"]):
            raise APIError(
                428,
                "precondition_required",
                f"{pl.id} requires accepting hosted-service operator terms before setting allowed_for={body.allowed_for}",
                extra={"plugin": pl.id, "licence": pl.manifest.licence.model_dump()},
            )
    existing_row = c.db.one("SELECT body FROM model_settings WHERE name=?", (name,))
    prev = json.loads(existing_row["body"]) if existing_row else {}
    saved: dict = {
        "load_on_demand": False,
        "sampling_policy_openai": "reject",
        "sampling_policy_anthropic": "clamp",
    }
    for k in ("load_on_demand", "sampling_policy_openai", "sampling_policy_anthropic"):
        if k in prev:
            saved[k] = prev[k]
    if prev.get("allowed_for_explicit") and prev.get("allowed_for") is not None:
        saved["allowed_for"] = prev["allowed_for"]
        saved["allowed_for_explicit"] = True
    elif prev.get("allowed_for") in ("organisation", "anyone"):
        saved["allowed_for"] = prev["allowed_for"]

    patch = body.model_dump(include=body.model_fields_set)
    for k in ("load_on_demand", "sampling_policy_openai", "sampling_policy_anthropic"):
        if k in patch:
            saved[k] = patch[k]
    if "allowed_for" in body.model_fields_set:
        if body.allowed_for is None:
            saved.pop("allowed_for", None)
            saved.pop("allowed_for_explicit", None)
        else:
            saved["allowed_for"] = body.allowed_for
            saved["allowed_for_explicit"] = True
    c.db.execute("INSERT INTO model_settings(name,body) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET body=excluded.body",
                 (name, json.dumps(saved)))
    c.db.event("model.settings", {"name": name, **saved}, p.name)
    return saved


@router.get("/telemetry")
async def telemetry(request: Request, p: Principal = Depends(require_admin)):
    """Telemetry snapshot: card state/hwmon sensors (no invented fake numbers), host stats, and runner metrics."""
    from ..control.inventory import _read_hwmon_sensors, match_hwmon_to_cards
    c = core(request)
    inv = await c.inventory_async()
    now = time.time()
    hwmon_raw = [] if c.settings.fake else await asyncio.to_thread(_read_hwmon_sensors)
    hwmon_map = {} if c.settings.fake else match_hwmon_to_cards([card.index for card in inv.cards], hwmon_raw)
    cards = []
    for card in inv.cards:
        busy = any(card.index in i.cards for i in c.controller.actual.values())
        hm = hwmon_map.get(card.index, {})
        temp_c = None if c.settings.fake else (card.temp_c if card.temp_c is not None else hm.get("temp_c"))
        power_w = None if c.settings.fake else hm.get("power_w")
        cards.append({"index": card.index, "temp_c": temp_c, "power_w": power_w, "busy": busy,
                      "note": "fake mode: no sensor values" if c.settings.fake else ("ok" if temp_c is not None else "no hwmon reading")})
    inst_rows = []
    for i in c.controller.actual.values():
        metrics = {}
        if i.state == "ready" and i.port:
            try:
                r = await c.supervisor._http.get(i.base_url + "/metrics", timeout=1.0)
                if r.status_code == 200:
                    metrics = r.json()
            except Exception:  # noqa: BLE001
                pass
        inst_rows.append({"key": i.key, "inflight": i.inflight, "waiting": i.waiting, "metrics": metrics})
    return {
        "ts": now,
        "host": {"cpu_threads": inv.host_cpu_threads, "ram_gb": inv.host_ram_gb},
        "cards": cards,
        "instances": inst_rows,
        "prefix_routing": c.gateway.prefix_stats() if c.gateway else {},
        "telemetry_paused": c.telemetry.is_paused,
    }


@router.get("/plans/suggested")
async def plans_suggested(request: Request, reserve_free: int = 0, p: Principal = Depends(require_admin)):
    c = core(request)
    inv = await c.inventory_async()
    return {"data": suggested_presets(c.registry, inv, c.downloads.weights_ready,
                                       reserve_free=max(0, reserve_free))}


class DiagnoseBody(BaseModel):
    reset_probe: bool = False


@router.post("/cards/diagnose")
async def cards_diagnose(request: Request, body: DiagnoseBody | None = None,
                         p: Principal = Depends(require_admin)):
    from ..control.telemetry import diagnose_cards
    c = core(request)
    c.telemetry.pause(20)
    try:
        return await asyncio.to_thread(diagnose_cards, c, reset_probe=bool(body and body.reset_probe))
    finally:
        c.telemetry.resume()


@router.get("/telemetry/history")
async def telemetry_history(request: Request, card: int | None = None, minutes: int = 60, limit: int = 300,
                            p: Principal = Depends(require_admin)):
    c = core(request)
    return {"data": c.telemetry.history(card=card, minutes=minutes, limit=limit), "paused": c.telemetry.is_paused}


@router.post("/telemetry/pause")
async def telemetry_pause(request: Request, seconds: float = 60.0, p: Principal = Depends(require_admin)):
    return core(request).telemetry.pause(seconds)


@router.post("/telemetry/resume")
async def telemetry_resume(request: Request, p: Principal = Depends(require_admin)):
    return core(request).telemetry.resume()


@router.get("/host/health")
async def get_host_health(request: Request, p: Principal = Depends(require_admin)):
    from ..control.telemetry import host_health
    return await asyncio.to_thread(host_health, core(request))


# ---------------------------------------------------------------- storage
@router.get("/storage")
async def storage_summary(request: Request, p: Principal = Depends(require_admin)):
    return core(request).storage.summary()


@router.delete("/storage/weights/{model_id:path}")
async def storage_delete_weight(model_id: str, request: Request, p: Principal = Depends(require_admin)):
    return core(request).storage.delete_weight(model_id, p.name)


@router.delete("/storage/caches/{cache_name}")
async def storage_delete_cache(cache_name: str, request: Request, p: Principal = Depends(require_admin)):
    return core(request).storage.delete_cache(cache_name, p.name)


class PruneBody(BaseModel):
    older_than_days: float = Field(default=30.0, ge=0.0)


@router.post("/storage/outputs/prune")
async def storage_prune_outputs(body: PruneBody, request: Request, p: Principal = Depends(require_admin)):
    return core(request).storage.prune_outputs(body.older_than_days, p.name)


# ---------------------------------------------------------------- outputs gallery
def _output_row(r, base_url: str, outputs_dir) -> dict:
    from pathlib import Path
    p = Path(r["path"])
    try:
        rel = p.relative_to(outputs_dir).as_posix()
        url = f"{base_url}/outputs/{rel}"
    except ValueError:
        url = ""
    poster_url = ""
    if r["poster_path"]:
        try:
            rel_p = Path(r["poster_path"]).relative_to(outputs_dir).as_posix()
            poster_url = f"{base_url}/outputs/{rel_p}"
        except ValueError:
            pass
    return {
        "id": r["id"],
        "kind": r["kind"],
        "model": r["model"],
        "prompt": r["prompt"],
        "url": url,
        "poster_url": poster_url,
        "mime": r["mime"],
        "size_bytes": r["size_bytes"],
        "metadata": json.loads(r["metadata_json"] or "{}"),
        "pinned": bool(r["pinned"]),
        "principal": r["principal"],
        "created": r["created"],
    }


def _require_write(p: Principal) -> None:
    if not p.can_write:
        raise APIError(403, "permission_error", "viewer role is read-only")


def _check_owner(r, p: Principal, label: str) -> None:
    if not p.is_admin and r["principal"] != p.owner_id:
        raise APIError(403, "permission_error", f"not allowed to access this {label}")


@router.get("/outputs")
async def list_outputs(request: Request, kind: str | None = None, limit: int = 100,
                       p: Principal = Depends(get_principal)):
    c = core(request)
    base = str(request.base_url).rstrip("/")
    lim = min(max(1, limit), 500)
    if p.is_admin:
        if kind:
            rows = c.db.all("SELECT * FROM outputs WHERE kind=? ORDER BY created DESC LIMIT ?", (kind, lim))
        else:
            rows = c.db.all("SELECT * FROM outputs ORDER BY created DESC LIMIT ?", (lim,))
    else:
        if kind:
            rows = c.db.all("SELECT * FROM outputs WHERE kind=? AND principal=? ORDER BY created DESC LIMIT ?",
                            (kind, p.owner_id, lim))
        else:
            rows = c.db.all("SELECT * FROM outputs WHERE principal=? ORDER BY created DESC LIMIT ?",
                            (p.owner_id, lim))
    return {"data": [_output_row(r, base, c.settings.outputs_dir) for r in rows]}


class OutputPatchBody(BaseModel):
    pinned: bool


@router.patch("/outputs/{out_id}")
async def patch_output(out_id: str, body: OutputPatchBody, request: Request, p: Principal = Depends(get_principal)):
    _require_write(p)
    c = core(request)
    r = c.db.one("SELECT * FROM outputs WHERE id=?", (out_id,))
    if not r:
        raise APIError(404, "not_found_error", f"output '{out_id}' not found")
    _check_owner(r, p, "output")
    c.db.execute("UPDATE outputs SET pinned=? WHERE id=?", (int(body.pinned), out_id))
    r = c.db.one("SELECT * FROM outputs WHERE id=?", (out_id,))
    base = str(request.base_url).rstrip("/")
    return _output_row(r, base, c.settings.outputs_dir)


@router.delete("/outputs/{out_id}")
async def delete_output(out_id: str, request: Request, p: Principal = Depends(get_principal)):
    from pathlib import Path
    _require_write(p)
    c = core(request)
    r = c.db.one("SELECT * FROM outputs WHERE id=?", (out_id,))
    if not r:
        raise APIError(404, "not_found_error", f"output '{out_id}' not found")
    _check_owner(r, p, "output")
    for p_str in (r["path"], r["poster_path"]):
        if not p_str:
            continue
        fp = Path(p_str)
        fp.unlink(missing_ok=True)
        fp.with_name(fp.name + ".meta.json").unlink(missing_ok=True)
    c.db.execute("DELETE FROM outputs WHERE id=?", (out_id,))
    return {"deleted": out_id}


# ---------------------------------------------------------------- persistent chat conversations
class ConversationBody(BaseModel):
    title: str = "New Chat"
    model: str = ""
    system_prompt: str = ""
    messages: list[dict] = Field(default_factory=list)


@router.get("/conversations")
async def list_conversations(request: Request, limit: int = 100, p: Principal = Depends(get_principal)):
    lim = min(max(1, limit), 300)
    if p.is_admin:
        rows = core(request).db.all(
            "SELECT id,title,model,system_prompt,messages_json,principal,created,updated "
            "FROM conversations ORDER BY updated DESC LIMIT ?",
            (lim,),
        )
    else:
        rows = core(request).db.all(
            "SELECT id,title,model,system_prompt,messages_json,principal,created,updated "
            "FROM conversations WHERE principal=? ORDER BY updated DESC LIMIT ?",
            (p.owner_id, lim),
        )
    return {"data": [{
        "id": r["id"], "title": r["title"], "model": r["model"], "system_prompt": r["system_prompt"],
        "message_count": len(json.loads(r["messages_json"] or "[]")),
        "principal": r["principal"], "created": r["created"], "updated": r["updated"],
    } for r in rows]}


@router.post("/conversations", status_code=201)
async def create_conversation(body: ConversationBody, request: Request, p: Principal = Depends(get_principal)):
    import uuid
    _require_write(p)
    cid = f"conv_{uuid.uuid4().hex[:12]}"
    now = time.time()
    owner = p.owner_id
    core(request).db.execute(
        "INSERT INTO conversations(id,title,model,system_prompt,messages_json,principal,created,updated) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (cid, body.title[:200], body.model, body.system_prompt, json.dumps(body.messages), owner, now, now),
    )
    return {"id": cid, "title": body.title[:200], "model": body.model, "system_prompt": body.system_prompt,
            "messages": body.messages, "principal": owner, "created": now, "updated": now}


@router.get("/conversations/{cid}")
async def get_conversation(cid: str, request: Request, p: Principal = Depends(get_principal)):
    r = core(request).db.one("SELECT * FROM conversations WHERE id=?", (cid,))
    if not r:
        raise APIError(404, "not_found_error", f"conversation '{cid}' not found")
    _check_owner(r, p, "conversation")
    return {
        "id": r["id"], "title": r["title"], "model": r["model"], "system_prompt": r["system_prompt"],
        "messages": json.loads(r["messages_json"] or "[]"),
        "principal": r["principal"], "created": r["created"], "updated": r["updated"],
    }


@router.put("/conversations/{cid}")
async def update_conversation(cid: str, body: ConversationBody, request: Request,
                              p: Principal = Depends(get_principal)):
    _require_write(p)
    c = core(request)
    r = c.db.one("SELECT * FROM conversations WHERE id=?", (cid,))
    if not r:
        raise APIError(404, "not_found_error", f"conversation '{cid}' not found")
    _check_owner(r, p, "conversation")
    now = time.time()
    c.db.execute(
        "UPDATE conversations SET title=?, model=?, system_prompt=?, messages_json=?, updated=? WHERE id=?",
        (body.title[:200], body.model, body.system_prompt, json.dumps(body.messages), now, cid),
    )
    return {"id": cid, "title": body.title[:200], "model": body.model, "system_prompt": body.system_prompt,
            "messages": body.messages, "updated": now}


@router.delete("/conversations/{cid}")
async def delete_conversation(cid: str, request: Request, p: Principal = Depends(get_principal)):
    _require_write(p)
    c = core(request)
    r = c.db.one("SELECT * FROM conversations WHERE id=?", (cid,))
    if not r:
        raise APIError(404, "not_found_error", f"conversation '{cid}' not found")
    _check_owner(r, p, "conversation")
    c.db.execute("DELETE FROM conversations WHERE id=?", (cid,))
    return {"deleted": cid}
