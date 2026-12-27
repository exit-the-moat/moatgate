"""Model resolution, per-instance queues and the runner proxy (plan sections 2 and 5).

- ``/v1/*`` requests are resolved by their ``model`` field to a loaded instance.
- One FIFO per instance: ``max_concurrency`` in flight, ``queue_depth`` waiting; full -> 429 (OpenAI) / 529
  (Anthropic) with Retry-After. A draining instance or a running switch -> 503 / 529 with the expected load time.
- Unknown model -> 404. Known but not loaded -> 503 naming the preset that would load it, unless the model has
  load-on-demand on (plan decision 4) and its cards are idle.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from ..auth import Principal
from ..control.plans import Assignment, Plan
from ..control.supervisor import Instance
from ..errors import APIError, overloaded
from ..plugins.registry import Plugin

log = logging.getLogger("moatgate.gateway")


@dataclass
class Target:
    name: str          # the local model name (never the alias)
    plugin: Plugin
    instance: Instance


def model_settings(db, name: str) -> dict:
    r = db.one("SELECT body FROM model_settings WHERE name=?", (name,))
    base = {"load_on_demand": False, "sampling_policy_openai": "reject", "sampling_policy_anthropic": "clamp"}
    if r:
        base.update(json.loads(r["body"]))
    return base


def _is_explicit_local_only(st: dict) -> bool:
    return st.get("allowed_for") == "local" and bool(st.get("allowed_for_explicit"))


class Gateway:
    def __init__(self, core):
        self.core = core
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=None, write=60.0, pool=None))
        self._rr: dict[str, int] = {}
        self._conv_owner: dict[str, dict[str, str]] = {}
        self._sys_owners: dict[str, dict[str, set[str]]] = {}
        self._prefix_owner = self._conv_owner
        self._inflight_tokens: dict[str, int] = {}
        self._assigned_convs: dict[str, int] = {}
        self._load_locks: dict[str, asyncio.Lock] = {}
        self.prefix_hits: int = 0
        self.prefix_misses: int = 0

    def cleanup_instance(self, inst_key: str) -> None:
        """Drop sticky routing and inflight counters for a stopped instance."""
        self._inflight_tokens.pop(inst_key, None)
        self._assigned_convs.pop(inst_key, None)
        for owners in self._conv_owner.values():
            stale = [ck for ck, ik in owners.items() if ik == inst_key]
            for ck in stale:
                owners.pop(ck, None)
        for sys_map in self._sys_owners.values():
            empty = []
            for sk, keys in sys_map.items():
                keys.discard(inst_key)
                if not keys:
                    empty.append(sk)
            for sk in empty:
                sys_map.pop(sk, None)

    def prefix_stats(self) -> dict:
        total = self.prefix_hits + self.prefix_misses
        tracked = sum(len(v) for v in self._conv_owner.values())
        return {
            "hits": self.prefix_hits,
            "misses": self.prefix_misses,
            "hit_rate": round(self.prefix_hits / total, 3) if total else 0.0,
            "tracked_prefixes": tracked,
            "tracked_convs": tracked,
            "assigned_convs": dict(self._assigned_convs),
            "inflight_tokens": dict(self._inflight_tokens),
        }

    @staticmethod
    def _canon_content(content: Any) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        return json.dumps(content, sort_keys=True, ensure_ascii=False)

    @classmethod
    def context_route_info(
        cls,
        messages: Any = None,
        system: Any = None,
        tools: Any = None,
        extra: str = "",
    ) -> dict[str, Any]:
        """Compute immutable conversation key (system/tools + full 1st non-system turn) and token pressure."""
        sys_parts: list[str] = []
        total_chars = 0
        if system:
            sys_s = cls._canon_content(system)
            sys_parts.append(f"system:{sys_s}")
            total_chars += len(sys_s)
        if tools:
            tools_s = json.dumps(tools, sort_keys=True, ensure_ascii=False)
            sys_parts.append(f"tools:{tools_s}")
            total_chars += len(tools_s)

        first_non_sys: str | None = None
        saw_non_sys = False
        if isinstance(messages, list):
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                role = str(msg.get("role", "user")).strip()
                content_s = cls._canon_content(msg.get("content", ""))
                total_chars += len(content_s) + 12
                if role in ("system", "developer") and not saw_non_sys:
                    sys_parts.append(f"system:{content_s}")
                else:
                    if not saw_non_sys:
                        first_non_sys = f"{role}:{content_s}"
                    saw_non_sys = True

        sys_raw = "|".join(sys_parts).strip()
        sys_key = hashlib.sha1(sys_raw.encode("utf-8", errors="ignore")).hexdigest()[:16] if sys_raw else None

        conv_parts = list(sys_parts)
        if first_non_sys is not None:
            conv_parts.append(first_non_sys)
        if extra:
            conv_parts.append(str(extra))
        conv_raw = "|".join(conv_parts).strip()
        conv_key = hashlib.sha1(conv_raw.encode("utf-8", errors="ignore")).hexdigest()[:16] if conv_raw else None
        return {
            "sys_key": sys_key,
            "sys_chars": len(sys_raw),
            "conv_key": conv_key,
            "est_tokens": max(1, total_chars // 4) if total_chars > 0 else 0,
        }

    @staticmethod
    def prefix_hash(messages: Any = None, system: Any = None, extra: str = "") -> str | None:
        """Compute deterministic conversation key (system prompt + full first non-system turn)."""
        return Gateway.context_route_info(messages=messages, system=system, extra=extra)["conv_key"]

    async def aclose(self) -> None:
        await self.http.aclose()

    def _hosted_service_blocked(self, p: Plugin) -> bool:
        if p.manifest.licence.hosted_service != "notice":
            return False
        row = self.core.db.one(
            "SELECT only_me, operator_terms_accepted FROM licence_notices WHERE plugin_id=?",
            (p.id,),
        )
        return not (row and row["operator_terms_accepted"] and not row["only_me"])

    # ------------------------------------------------------------------ lookup
    def lookup(self, requested: str, principal: Principal) -> tuple[str, Plugin]:
        reg = self.core.registry
        name = requested
        if not reg.by_model(name):
            alias = principal.resolve_alias(requested)
            if alias and reg.by_model(alias):
                name = alias
        p = reg.by_model(name)
        if not p:
            local = ", ".join(sorted(self.listable_names(principal))) or "none loaded"
            raise APIError(404, "not_found_error", f"model '{requested}' not found (local models: {local})",
                           param="model", code="model_not_found")
        if not principal.allows_model(name, p.manifest.modality):
            raise APIError(403, "permission_error", f"this API key is not allowed to use model '{name}'",
                           param="model")
        if not principal.is_admin:
            if self._hosted_service_blocked(p):
                raise APIError(
                    428,
                    "precondition_required",
                    f"{p.manifest.display_name} carries a hosted-service notice: operator hosted-service terms "
                    f"have not been accepted for non-admin use (POST /api/licences/{p.id}/acknowledge).",
                    param="model",
                    extra={"plugin": p.id, "licence": p.manifest.licence.model_dump()},
                )
            st = model_settings(self.core.db, name)
            if _is_explicit_local_only(st):
                raise APIError(
                    403,
                    "permission_error",
                    f"model '{name}' is restricted to local admin use (allowed_for=local)",
                    param="model",
                )
        return name, p

    def listable_names(self, principal: Principal | None = None, modality: str | None = None) -> list[str]:
        """Models a request would be accepted for right now (plan section 5c)."""
        out = []
        for p in self.core.registry.plugins.values():
            if modality and p.manifest.modality != modality:
                continue
            if principal and not principal.is_admin and self._hosted_service_blocked(p):
                continue
            for n in p.manifest.model_names:
                if principal and not principal.allows_model(n, p.manifest.modality):
                    continue
                st = model_settings(self.core.db, n)
                if principal and not principal.is_admin and _is_explicit_local_only(st):
                    continue
                if any(i.accepting and i.state == "ready" for i in self.core.controller.instances_for_model(n)):
                    out.append(n)
                elif st["load_on_demand"] and self._on_demand_assignment(p, n):
                    out.append(n)
        return out

    def presets_for(self, plugin_id: str) -> list[Plan]:
        return [pl for pl in self.core.plans.list() if any(a.plugin == plugin_id for a in pl.assignments)]

    def _on_demand_assignment(self, p: Plugin, name: str | None = None) -> Assignment | None:
        """An assignment that loads the plugin without stopping anything: from a preset whose cards for this plugin
        are idle, or the plugin's CPU topology."""
        ctl = self.core.controller
        if ctl.busy:
            return None
        busy = ctl.busy_cards()
        for pl in self.presets_for(p.id):
            for a in pl.assignments:
                t = p.manifest.topology(a.topology)
                if name and (t is None or name not in p.manifest.names_of(t)):
                    continue
                if a.plugin == p.id and not set(a.cards) & busy:
                    if ctl.validate(Plan(assignments=[*self._current(), a])).ok:
                        return a
        cpu = next((t for t in p.manifest.topologies if t.cards == 0
                    and (not name or name in p.manifest.names_of(t))), None)
        if cpu:
            a = Assignment(plugin=p.id, topology=cpu.name, cards=[])
            if ctl.validate(Plan(assignments=[*self._current(), a])).ok:
                return a
        return None

    def _current(self) -> list[Assignment]:
        cp = self.core.controller.current_plan
        return list(cp.assignments) if cp else []

    async def resolve(self, requested: str, principal: Principal, modality: str | None = None,
                      route: str | None = None, prefix_key: str | None = None,
                      route_info: dict[str, Any] | None = None) -> Target:
        name, p = self.lookup(requested, principal)
        if modality and p.manifest.modality != modality:
            raise APIError(400, "invalid_request_error", f"model '{name}' is a {p.manifest.modality} model and "
                                                         f"can't serve this route", param="model")
        if route and route not in p.manifest.api and not (route == "POST /v1/messages" and
                                                          "POST /v1/chat/completions" in p.manifest.api):
            raise APIError(400, "invalid_request_error", f"model '{name}' does not offer {route}", param="model")
        inst = self.pick(name, prefix_key=prefix_key, route_info=route_info)
        if inst:
            return Target(name, p, inst)
        ctl = self.core.controller
        insts = ctl.instances_for_model(name)
        if insts or (ctl.busy and any(a.plugin == p.id for a in ctl.current_switch.plan.assignments)):
            sw = ctl.current_switch
            eta = self._eta(p, sw.plan if sw else None)
            raise overloaded(f"model '{name}' is switching" + (f" to plan '{sw.plan.name}'" if sw else "")
                             + (f", ready in ~{eta / 60:.0f} min" if eta else ""), int(eta or 30), queue_full=False)
        # not loaded
        st = model_settings(self.core.db, name)
        if st["load_on_demand"]:
            a = self._on_demand_assignment(p, name)
            if a:
                return await self._load_on_demand(name, p, a)
        presets = self.presets_for(p.id)
        hint = ""
        if presets:
            pl = presets[0]
            a = next(x for x in pl.assignments if x.plugin == p.id)
            secs, _src = ctl.expected_load_s(p.id, a.topology)
            hint = f" Preset '{pl.name}' loads it" + (f" (last load took ~{secs / 60:.1f} min)" if secs else "") + "."
        why = " Load-on-demand is on, but its cards are busy." if st["load_on_demand"] else ""
        raise APIError(503, "overloaded_error", f"model '{name}' is not loaded.{hint}{why} An admin can apply a plan "
                                                "that includes it.", anthropic_status=529, code="model_not_loaded",
                       retry_after=None)

    def _eta(self, p: Plugin, plan: Plan | None) -> float | None:
        if not plan:
            return None
        a = next((x for x in plan.assignments if x.plugin == p.id), None)
        return self.core.controller.expected_load_s(p.id, a.topology)[0] if a else None

    async def _load_on_demand(self, name: str, p: Plugin, a: Assignment) -> Target:
        ctl = self.core.controller
        lock = self._load_locks.setdefault(p.id, asyncio.Lock())
        async with lock:
            inst = self.pick(name)
            if inst:
                return Target(name, p, inst)
            if ctl.busy and ctl.current_switch is not None:
                sw_existing = ctl.current_switch
                if any(x.plugin == p.id for x in sw_existing.plan.assignments):
                    while sw_existing.state == "running":
                        await asyncio.sleep(0.1)
                    inst = self.pick(name)
                    if inst:
                        return Target(name, p, inst)
                raise overloaded(f"model '{name}' is waiting for an active plan switch", 30, queue_full=False)
            fresh_a = self._on_demand_assignment(p, name) or a
            plan = Plan(name=f"on demand: {name}", assignments=[*self._current(), fresh_a])
            log.info("load on demand: %s (%s)", name, fresh_a)
            try:
                sw = await ctl.apply(plan, "load-on-demand")
            except RuntimeError as e:
                raise overloaded(f"model '{name}' load on demand busy: {e}", 15, queue_full=False) from e
            while sw.state == "running":
                await asyncio.sleep(0.1)
            inst = self.pick(name)
            if sw.state != "done" or not inst:
                raise APIError(503, "overloaded_error", f"load on demand of '{name}' failed: {sw.error}",
                               anthropic_status=529)
            return Target(name, p, inst)

    def pick(self, name: str, prefix_key: str | None = None, *,
             route_info: dict[str, Any] | None = None) -> Instance | None:
        """Context- & load-aware sticky routing across ready replicas (keeps conversations on starting pair)."""
        ready = sorted(
            (i for i in self.core.controller.instances_for_model(name) if i.accepting and i.state == "ready"),
            key=lambda i: i.key,
        )
        if not ready:
            return None

        conv_key = (route_info or {}).get("conv_key") or prefix_key
        sys_key = (route_info or {}).get("sys_key")
        sys_chars = int((route_info or {}).get("sys_chars") or 0)
        # Only track/match shared system-prompt prefixes that are long enough to benefit KV-cache reuse.
        use_sys_key = sys_key if (sys_key and sys_chars >= 256) else None
        owners = self._conv_owner.setdefault(name, {})
        sys_owners = self._sys_owners.setdefault(name, {})
        by_key = {i.key: i for i in ready}

        if conv_key:
            preferred_key = owners.get(conv_key)
            if preferred_key and preferred_key in by_key:
                pref = by_key[preferred_key]
                if pref.waiting < pref.topology.queue_depth:
                    if len(ready) > 1:
                        self.prefix_hits += 1
                    return pref
            if preferred_key:
                self._assigned_convs[preferred_key] = max(0, self._assigned_convs.get(preferred_key, 1) - 1)
                owners.pop(conv_key, None)

        warm_sys_keys = (sys_owners.get(use_sys_key, set()) & set(by_key.keys())) if use_sys_key else set()

        n = self._rr.get(name, 0)
        self._rr[name] = n + 1
        k_len = len(ready)
        _, chosen = min(
            enumerate(ready),
            key=lambda pair: (
                pair[1].inflight + pair[1].waiting,
                self._inflight_tokens.get(pair[1].key, 0),
                self._assigned_convs.get(pair[1].key, 0),
                0 if pair[1].key in warm_sys_keys else 1,
                (pair[0] - n) % k_len,
            ),
        )

        if len(ready) > 1 and (conv_key or use_sys_key):
            if chosen.key in warm_sys_keys:
                self.prefix_hits += 1
            else:
                self.prefix_misses += 1

        if conv_key:
            while len(owners) >= 2048:
                old_k = next(iter(owners))
                old_inst_key = owners.pop(old_k)
                self._assigned_convs[old_inst_key] = max(0, self._assigned_convs.get(old_inst_key, 1) - 1)
            owners[conv_key] = chosen.key
            self._assigned_convs[chosen.key] = self._assigned_convs.get(chosen.key, 0) + 1
        if use_sys_key:
            while len(sys_owners) >= 1024 and use_sys_key not in sys_owners:
                sys_owners.pop(next(iter(sys_owners)), None)
            sys_owners.setdefault(use_sys_key, set()).add(chosen.key)
        return chosen

    # ------------------------------------------------------------------ admission
    async def acquire(self, inst: Instance, est_tokens: int = 0) -> None:
        if not inst.accepting:
            raise overloaded(f"'{inst.key}' is draining for a plan switch", 30, queue_full=False)
        if inst.sem.locked() and inst.waiting >= inst.topology.queue_depth:
            raise overloaded(f"queue for '{inst.key}' is full ({inst.topology.max_concurrency} running, "
                             f"{inst.waiting} waiting)", 5, queue_full=True)
        tok = max(0, int(est_tokens))
        inst.waiting += 1
        if tok:
            self._inflight_tokens[inst.key] = self._inflight_tokens.get(inst.key, 0) + tok
        try:
            await inst.sem.acquire()
        except BaseException:
            if tok:
                self._inflight_tokens[inst.key] = max(0, self._inflight_tokens.get(inst.key, 0) - tok)
            raise
        finally:
            inst.waiting -= 1
        if not inst.accepting:
            if tok:
                self._inflight_tokens[inst.key] = max(0, self._inflight_tokens.get(inst.key, 0) - tok)
            inst.sem.release()
            raise overloaded(f"'{inst.key}' started draining while the request waited", 30, queue_full=False)
        inst.inflight += 1

    def release(self, inst: Instance, est_tokens: int = 0) -> None:
        tok = max(0, int(est_tokens))
        if tok:
            self._inflight_tokens[inst.key] = max(0, self._inflight_tokens.get(inst.key, 0) - tok)
        inst.inflight -= 1
        inst.sem.release()

    @contextlib.asynccontextmanager
    async def slot(self, inst: Instance, est_tokens: int = 0):
        await self.acquire(inst, est_tokens=est_tokens)
        try:
            yield
        finally:
            self.release(inst, est_tokens=est_tokens)

    # ------------------------------------------------------------------ runner calls
    async def post_json(self, inst: Instance, path: str, body: dict[str, Any]) -> httpx.Response:
        try:
            return await self.http.post(inst.base_url + path, json=body)
        except httpx.HTTPError as e:
            raise APIError(502, "api_error", f"runner '{inst.key}' did not answer: {type(e).__name__}") from e

    @staticmethod
    def runner_error(resp: httpx.Response) -> APIError:
        try:
            err = resp.json().get("error", {})
            msg, typ = err.get("message", resp.text), err.get("type", "api_error")
        except (ValueError, AttributeError):
            msg, typ = resp.text[:500], "api_error"
        typ = {400: "invalid_request_error", 404: "not_found_error", 413: "request_too_large", 429: "rate_limit_error",
               503: "overloaded_error"}.get(resp.status_code, typ if resp.status_code < 500 else "api_error")
        return APIError(resp.status_code if resp.status_code != 503 else 503, typ, msg,
                        anthropic_status=529 if resp.status_code == 503 else None)
