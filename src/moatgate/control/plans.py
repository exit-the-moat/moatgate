"""Card plans and their validation (plan section 4).

A plan = a list of (workload, topology, card set) + CPU-only workloads. Presets are saved plans with a name.
Hard checks block a plan; soft checks are warnings. Resource numbers a manifest doesn't have yet are listed as
"unmeasured" instead of being guessed.
"""

from __future__ import annotations

import time
import uuid
from typing import Callable

from pydantic import BaseModel, Field

from ..plugins.registry import Registry
from .inventory import Inventory

# guess (plan: "62 GB minus a reserve for the page cache"; the size of the reserve is not measured)
HOST_RAM_RESERVE_GB = 8.0


class Assignment(BaseModel):
    plugin: str
    topology: str
    cards: list[int] = Field(default_factory=list)
    cpus: list[int] | None = None


class Plan(BaseModel):
    id: str | None = None
    name: str = "unsaved plan"
    description: str = ""
    assignments: list[Assignment] = Field(default_factory=list)


class Validation(BaseModel):
    ok: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    unmeasured: list[str] = Field(default_factory=list)


def validate_plan(plan: Plan, reg: Registry, inv: Inventory,
                  weights_ready: Callable[..., tuple[bool, str]] | None = None) -> Validation:
    errors: list[str] = []
    warnings: list[str] = []
    unmeasured: list[str] = []
    used: dict[int, str] = {}
    ram_sum = cpu_sum = 0.0
    ram_known = cpu_known = True
    for a in plan.assignments:
        p = reg.get(a.plugin)
        label = f"{a.plugin}/{a.topology}"
        if not p:
            errors.append(f"{a.plugin}: plugin not installed")
            continue
        t = p.manifest.topology(a.topology)
        if not t:
            errors.append(f"{a.plugin}: no topology '{a.topology}' (has: "
                          f"{', '.join(x.name for x in p.manifest.topologies)})")
            continue
        if len(a.cards) != t.cards:
            errors.append(f"{label}: needs {t.cards} card(s), got {len(a.cards)}")
        for c in a.cards:
            card = inv.card(c)
            if card is None:
                errors.append(f"{label}: card {c} does not exist")
            elif not card.enabled:
                errors.append(f"{label}: card {c} is disabled in the inventory")
            if c in used:
                errors.append(f"card {c} is used twice ({used[c]} and {label})")
            used[c] = label
        if t.links == "required" and len(a.cards) >= 2 and not inv.connected(a.cards):
            pairs = inv.linked_pairs()
            errors.append(f"{label}: needs {t.cards} linked cards; cards {a.cards} are not linked "
                          f"(linked pairs here: {pairs or 'none'})")
        if weights_ready:
            ok, why = weights_ready(a.plugin, a.topology)
            if not ok:
                errors.append(f"{label}: {why}")
        # card DRAM (hard, once measured)
        if t.cards:
            if t.card_dram_gb == "unmeasured":
                unmeasured.append(f"{label}: card DRAM")
            else:
                for c in a.cards:
                    card = inv.card(c)
                    if card and card.dram_usable_gb is not None and t.card_dram_gb > card.dram_usable_gb:
                        errors.append(f"{label}: needs {t.card_dram_gb} GB per card, card {c} has "
                                      f"{card.dram_usable_gb} GB usable")
            # slot the workload was measured on (soft)
            if t.measured_on:
                for c in a.cards:
                    card = inv.card(c)
                    if card and not any(m in card.pcie for m in t.measured_on):
                        warnings.append(f"{label}: measured on {', '.join(t.measured_on)} only; card {c} is "
                                        f"{card.pcie}: speed unmeasured there")
        if t.host_ram_gb == "unmeasured":
            unmeasured.append(f"{label}: host RAM")
            ram_known = False
        else:
            ram_sum += float(t.host_ram_gb)
        if t.cpu_threads == "unmeasured":
            unmeasured.append(f"{label}: CPU threads")
            cpu_known = False
        else:
            cpu_sum += float(t.cpu_threads)
    budget = inv.host_ram_gb - HOST_RAM_RESERVE_GB
    if inv.host_ram_gb > 0 and ram_sum > budget:
        warnings.append(f"host RAM: the plan needs {ram_sum:g} GB, {budget:g} GB available after a "
                        f"{HOST_RAM_RESERVE_GB:g} GB page-cache reserve (reserve size is a guess)"
                        + ("" if ram_known else "; some workloads unmeasured"))
    if cpu_sum > inv.host_cpu_threads:
        warnings.append(f"host CPU: {cpu_sum:g} pinned threads on {inv.host_cpu_threads}; workloads slow each "
                        "other down (Ep0 measured 2-3x host-time inflation from a concurrent job)"
                        + ("" if cpu_known else "; some workloads unmeasured"))
    card_workloads = [a for a in plan.assignments if a.cards]
    cpu_workloads = [a for a in plan.assignments if not a.cards]
    if card_workloads and cpu_workloads:
        warnings.append("CPU workloads share the host CPU with the card workloads' host threads; expect slower "
                        "prefill while they run")
    return Validation(ok=not errors, errors=errors, warnings=warnings, unmeasured=unmeasured)


class PlanStore:
    """Saved presets in SQLite."""

    def __init__(self, db):
        self.db = db

    def list(self) -> list[Plan]:
        import json
        return [Plan(**json.loads(r["body"])) for r in self.db.all("SELECT body FROM plans ORDER BY created")]

    def get(self, pid: str) -> Plan | None:
        import json
        r = self.db.one("SELECT body FROM plans WHERE id=?", (pid,))
        return Plan(**json.loads(r["body"])) if r else None

    def save(self, plan: Plan) -> Plan:
        now = time.time()
        if not plan.id:
            plan.id = uuid.uuid4().hex[:10]
        body = plan.model_dump_json()
        self.db.execute("INSERT INTO plans(id,name,body,created,updated) VALUES(?,?,?,?,?) ON CONFLICT(id) DO "
                        "UPDATE SET name=excluded.name, body=excluded.body, updated=excluded.updated",
                        (plan.id, plan.name, body, now, now))
        return plan

    def delete(self, pid: str) -> None:
        self.db.execute("DELETE FROM plans WHERE id=?", (pid,))


def suggested_presets(reg: Registry, inv: Inventory, weights_ready=None, reserve_free: int = 0) -> list[dict]:
    """Generate hardware-fit preset suggestions for the current cards, links, and installed plugins."""
    enabled_cards = [c.index for c in inv.cards if c.enabled]
    keep_free = max(0, int(reserve_free))
    usable_cards = enabled_cards[:max(0, len(enabled_cards) - keep_free)] if keep_free else list(enabled_cards)
    if not usable_cards and not any(t.cards == 0 for p in reg.plugins.values() for t in p.manifest.topologies):
        return []
    out: list[dict] = []
    seen_sigs: set[tuple] = set()

    def _add(name: str, assignments: list[Assignment], description: str) -> None:
        if not assignments:
            return
        sig = tuple((a.plugin, a.topology, tuple(a.cards)) for a in assignments)
        if sig in seen_sigs:
            return
        plan = Plan(id=f"suggested-{len(out) + 1}", name=name, assignments=assignments)
        v = validate_plan(plan, reg, inv, None)
        if not v.ok:
            return
        seen_sigs.add(sig)
        out.append({
            "id": plan.id,
            "name": name,
            "description": description,
            "assignments": [a.model_dump() for a in assignments],
            "warnings": v.warnings,
            "weights_ok": all(
                weights_ready(a.plugin, a.topology)[0]
                for a in assignments
            ) if weights_ready else True,
        })

    def _fit_cards(n_cards: int, need_links: bool, used: set[int]) -> list[int] | None:
        if n_cards == 0:
            return []
        avail = [c for c in usable_cards if c not in used]
        if len(avail) < n_cards:
            return None
        if n_cards == 1:
            return [avail[0]]
        from itertools import combinations
        for combo in combinations(avail, n_cards):
            cl = list(combo)
            if not need_links or inv.connected(cl):
                return cl
        return None

    # 1. Single-plugin max-copies preset per installed 1-card plugin (respecting reserve_free)
    leave_one_emitted = False
    for pid, p in sorted(reg.plugins.items()):
        t1 = next((t for t in p.manifest.topologies if t.cards == 1), None)
        if t1 and len(usable_cards) >= 2:
            copies = [Assignment(plugin=pid, topology=t1.name, cards=[c]) for c in usable_cards]
            _add(
                f"{p.manifest.display_name} ({len(copies)}x copies" + (f", {keep_free} free" if keep_free else "") + ")",
                copies,
                f"Fill {len(copies)} usable card(s) with independent copies"
                + (f", leaving {keep_free} card(s) free" if keep_free else " for throughput + prefix routing"),
            )
        if t1 and keep_free == 0 and not leave_one_emitted and len(enabled_cards) >= 2:
            subset = enabled_cards[:-1]
            copies_minus = [Assignment(plugin=pid, topology=t1.name, cards=[c]) for c in subset]
            _add(
                f"Leave 1 card free: {p.manifest.display_name} ({len(copies_minus)}x)",
                copies_minus,
                f"Run {len(copies_minus)} copies on cards {subset} and leave card {enabled_cards[-1]} free for dev/on-demand",
            )
            leave_one_emitted = True

    # 2. Largest single multi-card or 1-card studio/flagship plugin
    for pid, p in sorted(reg.plugins.items()):
        best_t = max(p.manifest.topologies, key=lambda t: t.cards)
        cards = _fit_cards(best_t.cards, best_t.links == "required", set())
        if cards is not None:
            _add(f"Focus: {p.manifest.display_name} ({best_t.name})",
                 [Assignment(plugin=pid, topology=best_t.name, cards=cards)],
                 f"Dedicated {best_t.cards}-card deployment of {p.manifest.display_name}")

    # 3. Greedy multi-modality studio pack: combine chat + image/video/audio/cpu side-by-side
    by_mod: dict[str, list] = {}
    for p in sorted(reg.plugins.values(), key=lambda x: x.id):
        by_mod.setdefault(p.manifest.modality, []).append(p)
    pack: list[Assignment] = []
    used: set[int] = set()
    for mod in ("chat", "image", "audio_tts", "audio_stt", "music", "video"):
        for p in by_mod.get(mod, []):
            for t in sorted(p.manifest.topologies, key=lambda x: x.cards):
                cards = _fit_cards(t.cards, t.links == "required", used)
                if cards is not None:
                    pack.append(Assignment(plugin=p.id, topology=t.name, cards=cards))
                    used.update(cards)
                    break
            if any(a.plugin == p.id for a in pack):
                break
    if len(pack) >= 2:
        _add("Multi-Modality Studio Pack", pack,
             "Pack chat + media + audio/CPU plugins side by side across available hardware")

    out.sort(key=lambda item: (0 if item.get("weights_ok", True) else 1))
    return out[:24]
