"""The switch state machine: desired plan -> actual plan (plan section 4, "Switching flow").

1. Diff: keep / stop / start. Kept instances are untouched.
2. Drain what stops (new requests get 503/529 + Retry-After; in-flight ones may finish up to the drain timeout).
3. Stop: SIGTERM -> close marker -> SIGKILL after the timeout. Result clean or unclean.
4. Reset only where needed: after an unclean stop (``reset_after_stop: unclean``) or always (``always``). The reset unit
   is the whole linked card group; a kept instance on that group is stopped and restarted too, and the switch says so.
5. Start the new instances (first-time cache builds one at a time, the rest in parallel).
6. Load + warm-up = the health check. A known device-open failure -> reset that group -> retry once. A second failure
   -> roll back to the previous plan.
7. Ready -> the router serves the model names.

One switch at a time (a global lock): two UI clicks can't race.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import Settings
from ..db import DB
from ..plugins.registry import Registry
from .inventory import Inventory
from .plans import Assignment, Plan, Validation, validate_plan
from .supervisor import Instance, Supervisor, cache_key, instance_key

log = logging.getLogger("moatgate.switch")

STEPS = [
    ("drain", "Drain", "finish running requests, stop new ones"),
    ("stop", "Stop & reset", "only the cards that change; reset only if a card did not close cleanly"),
    ("load", "Load", "weights from the models volume, build caches on first use"),
    ("warmup", "Warm-up", "the workload's own warm-up doubles as the health check"),
    ("serve", "Serve", "endpoints go live, queue opens"),
]


_SMOKE_ONLY_MARKERS = frozenset({".fake_cache_built", ".fake_fail_count"})


def _has_warm_cache(cache_dir: Path, *, fake: bool = False) -> bool:
    """Return True only if ``cache_dir`` contains at least one non-empty real cache file.

    Empty directories (or dirs with only empty subdirs / fake smoke markers in real mode)
    must still be treated as cold builds so first-time cache builds stay serialized.
    """
    if not cache_dir.is_dir():
        return False
    for p in cache_dir.rglob("*"):
        try:
            if not p.is_file():
                continue
            if not fake and p.name in _SMOKE_ONLY_MARKERS:
                continue
            rel_parts = p.relative_to(cache_dir).parts
            if rel_parts and (rel_parts[0] == "native" or rel_parts[0].startswith("ttlogs_")):
                continue
            if p.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


class PlanError(Exception):
    def __init__(self, validation: Validation):
        super().__init__("; ".join(validation.errors))
        self.validation = validation


@dataclass
class Switch:
    id: str
    plan: Plan
    previous: Plan | None
    state: str = "running"            # running | done | failed | rolled_back | cancelled
    steps: list[dict] = field(default_factory=lambda: [
        {"id": s, "name": n, "hint": h, "state": "waiting", "detail": ""} for s, n, h in STEPS])
    items: list[dict] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    started: float = field(default_factory=time.time)
    finished: float | None = None
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    cancel_requested: bool = False
    _subs: list[asyncio.Queue] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        done = sum(1 for s in self.steps if s["state"] == "done")
        now = next((i for i, s in enumerate(self.steps) if s["state"] == "now"), None)
        return {"id": self.id, "plan": self.plan.model_dump(), "previous_plan_id": self.previous.id
                if self.previous else None, "state": self.state, "steps": self.steps, "items": self.items,
                "log": self.log[-300:], "started": self.started, "finished": self.finished, "error": self.error,
                "warnings": self.warnings, "progress": round(done / len(self.steps), 3),
                "current_step": now + 1 if now is not None else None,
                "elapsed_s": round((self.finished or time.time()) - self.started, 1)}

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._subs.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._subs:
            self._subs.remove(q)

    def publish(self) -> None:
        snap = self.to_dict()
        for q in list(self._subs):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(snap)

    def say(self, msg: str) -> None:
        line = time.strftime("%H:%M:%S ") + msg
        self.log.append(line)
        log.info("switch %s: %s", self.id, msg)
        self.publish()

    def step(self, sid: str, state: str, detail: str = "") -> None:
        for s in self.steps:
            if s["id"] == sid:
                s["state"] = state
                if detail:
                    s["detail"] = detail
        self.publish()

    def item(self, key: str) -> dict:
        return next(i for i in self.items if i["key"] == key)


class Controller:
    def __init__(self, settings: Settings, db: DB, registry: Registry, supervisor: Supervisor,
                 inventory_fn, weights_ready):
        self.settings = settings
        self.db = db
        self.registry = registry
        self.sup = supervisor
        self.inventory_fn = inventory_fn
        self.weights_ready = weights_ready
        self.actual: dict[str, Instance] = {}
        self._starting: dict[str, Instance] = {}
        self._shutting_down: bool = False
        self.on_instance_stopped = None
        self.current_plan: Plan | None = None
        self.switches: dict[str, Switch] = {}
        self.current_switch: Switch | None = None
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        last = db.get_meta("last_plan")
        self.last_plan: Plan | None = Plan(**json.loads(last)) if last else None

    @property
    def busy(self) -> bool:
        return self.current_switch is not None and self.current_switch.state == "running"

    # ------------------------------------------------------------------ queries
    def instances_for_model(self, name: str) -> list[Instance]:
        return [i for i in self.actual.values() if name in i.model_names]

    def expected_load_s(self, plugin_id: str, topology: str) -> tuple[float | None, str]:
        """Last measured load of the same cache key, else the manifest's load_min (cold) as a hint."""
        p = self.registry.get(plugin_id)
        if not p:
            return None, "unknown"
        t = p.manifest.topology(topology)
        if not t:
            return None, "unknown"
        r = self.db.one("SELECT seconds FROM load_history WHERE cache_key=? ORDER BY ts DESC LIMIT 1",
                        (f"{plugin_id}/{cache_key(p, t)}",))
        if r:
            return float(r["seconds"]), "last load here"
        if t.load_min.cold:
            return t.load_min.cold * 60, t.load_min_source or "plugin manifest"
        return None, "no load measured yet"

    def validate(self, plan: Plan) -> Validation:
        return validate_plan(plan, self.registry, self.inventory_fn(), self.weights_ready)

    def busy_cards(self) -> set[int]:
        return {c for i in self.actual.values() for c in i.cards}

    # ------------------------------------------------------------------ apply
    async def apply(self, plan: Plan, principal: str = "admin", extra_env: dict[str, dict[str, str]] | None = None,
                    ) -> Switch:
        if self._shutting_down:
            raise RuntimeError("moatgate is shutting down")
        if self.busy:
            raise RuntimeError(f"a switch is already running ({self.current_switch.id})")
        v = self.validate(plan)
        if not v.ok:
            raise PlanError(v)
        sw = Switch(id=uuid.uuid4().hex[:10], plan=plan, previous=self.current_plan, warnings=v.warnings)
        self.switches[sw.id] = sw
        self.current_switch = sw
        self.db.event("switch.start", {"id": sw.id, "plan": plan.model_dump()}, principal)
        self._task = asyncio.create_task(self._run(sw, extra_env or {}))
        return sw

    def cancel(self, sid: str) -> bool:
        sw = self.switches.get(sid)
        if not sw or sw.state != "running":
            return False
        sw.cancel_requested = True
        sw.say("cancel requested: rolling back after the current step")
        return True

    async def wait(self, sid: str, timeout: float = 120) -> Switch:
        sw = self.switches[sid]
        t0 = time.monotonic()
        while sw.state == "running" and time.monotonic() - t0 < timeout:
            await asyncio.sleep(0.05)
        return sw

    def _new_instance(self, a: Assignment, extra_env: dict[str, dict[str, str]]) -> Instance:
        p = self.registry.get(a.plugin)
        t = p.manifest.topology(a.topology)
        key = instance_key(a.plugin, a.topology, a.cards)
        return Instance(plugin=p, topology=t, cards=list(a.cards), cpus=a.cpus, extra_env=extra_env.get(key, {}))

    async def _run(self, sw: Switch, extra_env: dict[str, dict[str, str]]) -> None:
        async with self._lock:
            if self._shutting_down:
                sw.state, sw.error = "cancelled", "moatgate is shutting down"
                sw.finished = time.time()
                sw.publish()
                return
            try:
                await self._run_locked(sw, extra_env)
            except Exception as e:  # noqa: BLE001
                log.exception("switch %s crashed", sw.id)
                sw.state, sw.error = "failed", f"{type(e).__name__}: {e}"
                sw.say(f"switch failed: {sw.error}")
            finally:
                sw.finished = time.time()
                self.db.execute("INSERT OR REPLACE INTO switches(id,body,created) VALUES(?,?,?)",
                                (sw.id, json.dumps(sw.to_dict()), sw.started))
                self.db.event("switch.end", {"id": sw.id, "state": sw.state, "error": sw.error})
                sw.publish()

    async def _run_locked(self, sw: Switch, extra_env: dict[str, dict[str, str]]) -> None:
        inv: Inventory = self.inventory_fn()
        desired = {instance_key(a.plugin, a.topology, a.cards): a for a in sw.plan.assignments}
        keep = [k for k in desired if k in self.actual and self.actual[k].state == "ready"]
        stop = [k for k in self.actual if k not in desired or k not in keep]
        start = [k for k in desired if k not in keep]
        for k in keep:
            i = self.actual[k]
            sw.items.append({"key": k, "action": "keep", "cards": i.cards, "label": i.plugin.manifest.display_name,
                             "state": "ready", "phase": "ready", "progress": 1.0, "detail": "unchanged · keeps serving"})
        for k in stop:
            i = self.actual[k]
            sw.items.append({"key": k, "action": "stop", "cards": i.cards, "label": i.plugin.manifest.display_name,
                             "state": i.state, "phase": i.phase, "progress": 0.0, "detail": ""})
        for k in start:
            a = desired[k]
            p = self.registry.get(a.plugin)
            exp, src = self.expected_load_s(a.plugin, a.topology)
            sw.items.append({"key": k, "action": "start", "cards": a.cards, "label": p.manifest.display_name,
                             "state": "waiting", "phase": "waiting", "progress": 0.0, "detail": "",
                             "expected_s": exp, "expected_source": src})
        sw.say(f"diff: keep {len(keep)}, stop {len(stop)}, start {len(start)}")
        stopped: list[tuple[Instance, bool]] = []

        # 1-2. drain + stop
        await self._drain_and_stop(sw, [self.actual[k] for k in stop], stopped)

        # 4. reset decision (reset unit = linked group)
        need_reset: set[int] = set()
        for inst, clean in stopped:
            policy = inst.topology.reset_after_stop
            if inst.cards and (policy == "always" or (policy == "unclean" and not clean)):
                for c in inst.cards:
                    need_reset.update(inv.reset_group(c))
        if need_reset:
            # kept instances on a group that must be reset are stopped and restarted too
            hit = [k for k in keep if set(self.actual[k].cards) & need_reset]
            for k in hit:
                sw.say(f"the reset of cards {sorted(need_reset)} also stops {k}; it is restarted afterwards")
                it = sw.item(k)
                it.update(action="restart", detail="restarted: shares a linked card group with a reset")
                keep.remove(k)
                start.append(k)
            await self._drain_and_stop(sw, [self.actual[k] for k in hit], stopped, step_done=False)
            sw.say(f"reset cards {sorted(need_reset)} (a card did not close cleanly)")
            ok, out = await self.sup.reset(sorted(need_reset))
            sw.say(f"reset {'ok' if ok else 'FAILED'}: {out.strip()[:200]}")
            if not ok:
                return await self._fail_and_rollback(sw, stopped, [], "card reset failed")
        sw.step("stop", "done", f"{len(stopped)} stopped" + (f", reset cards {sorted(need_reset)}"
                                                             if need_reset else ", no reset needed"))
        if sw.cancel_requested:
            return await self._fail_and_rollback(sw, stopped, [], "cancelled", cancelled=True)

        # 5-6. start + load + warm-up
        sw.step("load", "now")
        new: list[Instance] = []
        for k in start:
            a = desired.get(k)
            if a is None:  # restarted kept instance from the previous plan
                prev = self.current_plan.assignments if self.current_plan else []
                a = next(x for x in prev if instance_key(x.plugin, x.topology, x.cards) == k)
            new.append(self._new_instance(a, extra_env))
        results = await self._start_all(sw, new, inv)
        failed = [i for i, ok in results if not ok]
        if failed or sw.cancel_requested:
            if sw.cancel_requested and not failed:
                why = "cancelled"
            else:
                parts = []
                for i in failed:
                    if i.reset_retried:
                        parts.append(f"{i.key} did not come up after a reset and one retry")
                    else:
                        reason = i.fail_reason or "startup failed"
                        parts.append(f"{i.key} did not come up ({reason}; no reset/retry)")
                why = "; ".join(parts)
            return await self._fail_and_rollback(sw, stopped, new, why, cancelled=sw.cancel_requested)
        sw.step("load", "done")
        sw.step("warmup", "done")

        # 7. serve
        for i in new:
            i.accepting = True
            self.actual[i.key] = i
            sw.item(i.key).update(state="ready", phase="ready", progress=1.0, detail="serving")
        self.current_plan = sw.plan
        self.last_plan = sw.plan
        self.db.set_meta("last_plan", sw.plan.model_dump_json())
        sw.step("serve", "done", f"{len(self.actual)} instance(s) serving")
        sw.state = "done"
        sw.say("switch done")

    async def _drain_and_stop(self, sw: Switch, insts: list[Instance], stopped: list, step_done: bool = True) -> None:
        sw.step("drain", "now")
        for i in insts:
            i.accepting = False
            i.state = "draining"
            sw.item(i.key).update(state="draining", detail="draining")
        t0 = time.monotonic()
        while any(i.inflight for i in insts) and time.monotonic() - t0 < self.settings.drain_timeout_s \
                and not sw.cancel_requested:
            await asyncio.sleep(0.05)
        left = sum(i.inflight for i in insts)
        sw.say(f"drained {len(insts)} instance(s)" + (f", {left} request(s) cut at the drain timeout" if left else ""))
        if step_done:
            sw.step("drain", "done")
            sw.step("stop", "now")
        results = await asyncio.gather(*(self.sup.stop(i) for i in insts))
        for i, clean in zip(insts, results):
            self.actual.pop(i.key, None)
            if self.on_instance_stopped:
                self.on_instance_stopped(i.key)
            stopped.append((i, clean))
            sw.item(i.key).update(state=i.state, detail="closed cleanly" if clean else "no close marker: unclean")
            sw.say(f"stopped {i.key}: {'clean' if clean else 'UNCLEAN (no close marker)'}")

    def _is_cold_build(self, inst: Instance) -> bool:
        if not inst.cards:
            return False
        cache_dir = self.settings.cache_dir / inst.plugin.id / cache_key(inst.plugin, inst.topology)
        return not _has_warm_cache(cache_dir, fake=self.settings.fake)

    async def _start_all(self, sw: Switch, new: list[Instance], inv: Inventory) -> list[tuple[Instance, bool]]:
        first_build = [i for i in new if self._is_cold_build(i)]
        rest = [i for i in new if i not in first_build]
        for i in new:
            self._starting[i.key] = i
        out: list[tuple[Instance, bool]] = []
        try:
            # cache builds one at a time (Ep3 lesson: never build caches twice at once on one disk), the rest in parallel
            par = asyncio.gather(*(self._bring_up(sw, i, inv) for i in rest))
            for i in first_build:
                out.append((i, await self._bring_up(sw, i, inv)))
            out.extend(zip(rest, await par))
        finally:
            for i in new:
                self._starting.pop(i.key, None)
        return out

    async def _bring_up(self, sw: Switch, inst: Instance, inv: Inventory, *, item: dict | None = None) -> bool:
        it = item if item is not None else sw.item(inst.key)
        inst.reset_retried = False
        inst.fail_reason = ""
        for attempt in (1, 2):
            if sw.cancel_requested or self._shutting_down:
                inst.fail_reason = "cancelled"
                return False
            try:
                self.sup.start(inst)
            except Exception as ex:  # noqa: BLE001
                inst.fail_reason = f"start failed: {type(ex).__name__}: {ex}"
                sw.say(f"{inst.key} start failed: {inst.fail_reason}")
                break
            it.update(state="starting", detail=f"attempt {attempt}")
            sw.say(f"start {inst.key} (attempt {attempt})")

            def progress():
                it.update(state=inst.state, phase=inst.phase, progress=inst.progress, detail=inst.detail)
                if inst.phase == "warmup":
                    sw.step("warmup", "now")
                sw.publish()

            exp, _ = self.expected_load_s(inst.plugin.id, inst.topology.name)
            cold_floor = 0.0
            if self._is_cold_build(inst) and inst.topology.load_min and inst.topology.load_min.cold:
                cold_floor = 3.0 * float(inst.topology.load_min.cold) * 60.0
            timeout = max(600.0, 3 * (exp or 0), cold_floor) if not self.settings.fake else 120.0
            res = await self.sup.wait_ready(inst, timeout, progress)
            progress()
            if res == "ready":
                secs = inst.ready_at - inst.started_at
                self.db.execute("INSERT INTO load_history(cache_key,instance,seconds,cold,ts) VALUES(?,?,?,?,?)",
                                (f"{inst.plugin.id}/{cache_key(inst.plugin, inst.topology)}", inst.key, secs,
                                 int(inst.cache_built), time.time()))
                sw.say(f"{inst.key} ready after {secs:.1f} s")
                return True
            tail = " | ".join(list(inst.tail)[-3:])
            if inst.alive():
                await self.sup.stop(inst, timeout_s=25)
            if res == "open_failure" and attempt == 1 and inst.cards:
                group = sorted({g for c in inst.cards for g in inv.reset_group(c)})
                live_and_starting = {**self.actual, **self._starting}
                others = [k for k, i in live_and_starting.items() if k != inst.key and set(i.cards) & set(group)]
                if others:
                    inst.fail_reason = f"device open failed; reset of {group} skipped because {others} active"
                    sw.say(f"{inst.key}: device open failed, but a reset of {group} would stop {others}; not retried")
                    break
                sw.say(f"{inst.key}: known device-open failure ({tail[-160:]}); reset cards {group}, retry once")
                ok, out = await self.sup.reset(group)
                sw.say(f"reset {'ok' if ok else 'FAILED'}")
                if not ok:
                    inst.fail_reason = f"device open failed and card reset of {group} failed"
                    break
                inst.reset_retried = True
                continue
            inst.fail_reason = f"{res}: {tail[-160:]}" if tail else res
            sw.say(f"{inst.key} failed ({res}): {tail[-200:]}")
            break
        inst.state = "failed"
        it.update(
            state="failed",
            detail=("did not come up after a reset and one retry; host soft reboot may be needed"
                    if inst.reset_retried else f"did not come up ({inst.fail_reason or 'failed'})"),
        )
        return False

    async def _fail_and_rollback(self, sw: Switch, stopped: list[tuple[Instance, bool]], new: list[Instance],
                                 why: str, cancelled: bool = False) -> None:
        sw.say(f"rolling back: {why}")
        for s in sw.steps:
            if s["state"] == "now":
                s["state"] = "failed"
        for i in new:
            if i.alive():
                await self.sup.stop(i)
            self.actual.pop(i.key, None)
            if self.on_instance_stopped:
                self.on_instance_stopped(i.key)
        # bring back what was stopped (best effort), with the same reset rules
        inv = self.inventory_fn()
        restored = []
        for old, _clean in stopped:
            if old.key in self.actual:
                continue
            again = Instance(plugin=old.plugin, topology=old.topology, cards=old.cards, cpus=old.cpus,
                             extra_env={k: v for k, v in old.extra_env.items() if not k.startswith("MOATGATE_FAKE_")})
            restore_it = {"key": again.key, "action": "restore", "cards": again.cards,
                          "label": again.plugin.manifest.display_name, "state": "waiting", "phase": "waiting",
                          "progress": 0.0, "detail": "restoring the previous plan"}
            sw.items.append(restore_it)
            ok = await self._bring_up(sw, again, inv, item=restore_it)
            if ok:
                again.accepting = True
                self.actual[again.key] = again
                restore_it.update(state="ready", phase="ready", progress=1.0, detail="restored")
                restored.append(again.key)
        sw.state = "cancelled" if cancelled else ("rolled_back" if restored or not stopped else "failed")
        sw.error = why
        sw.say(f"previous plan restored ({len(restored)} instance(s))" if restored else "nothing to restore")

    # ------------------------------------------------------------------ stop everything (shutdown / update)
    async def stop_all(self, reason: str = "shutdown") -> list[tuple[str, bool]]:
        if reason == "shutdown":
            self._shutting_down = True
        async with self._lock:
            insts = list(self.actual.values())
            for i in insts:
                i.accepting = False
            t0 = time.monotonic()
            while any(i.inflight for i in insts) and time.monotonic() - t0 < self.settings.drain_timeout_s:
                await asyncio.sleep(0.05)
            res = await asyncio.gather(*(self.sup.stop(i) for i in insts))
            for i in insts:
                if self.on_instance_stopped:
                    self.on_instance_stopped(i.key)
            self.actual.clear()
            self.current_plan = None
            self.db.event("instances.stop_all", {"reason": reason, "clean": dict((i.key, c) for i, c in
                                                                                zip(insts, res))})
            return [(i.key, c) for i, c in zip(insts, res)]
