"""Hardware fit check per release and topology against the live inventory (plan section 7b, "Finding plugins").

Results: ``fits_now``, ``fits_other_plan`` (cards busy), ``no`` (with the reason), ``untested`` (board not in the
release's list). Missing measurements show as "unmeasured", not as a guess.
"""

from __future__ import annotations

import itertools
import re

from ..control.inventory import Inventory


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def _min_ok(spec: str | None, have: str | None) -> bool | None:
    if not spec or not have:
        return None
    m = re.match(r"\s*>=\s*([\d.]+)", spec)
    return _ver(have) >= _ver(m.group(1)) if m else None


def _num(v):
    return None if v in (None, "unmeasured") or isinstance(v, str) else float(v)


def card_sets(inv: Inventory, n: int, linked: bool) -> list[list[int]]:
    cards = [c.index for c in inv.cards if c.enabled]
    out = []
    for combo in itertools.combinations(cards, n):
        if not linked or inv.connected(list(combo)):
            out.append(list(combo))
    return out


def fit_topology(topo: dict, release: dict, inv: Inventory, busy: set[int], disk_free_gb: float | None,
                 need_disk_gb: float | None) -> dict:
    n = int(topo.get("cards", 0))
    linked = topo.get("links") == "required"
    reasons, unmeasured = [], []
    status = "fits_now"
    if n:
        sets = card_sets(inv, n, linked)
        if not sets:
            have = len([c for c in inv.cards if c.enabled])
            if have < n:
                reasons.append(f"needs {n} cards: you have {have}")
            else:
                reasons.append(f"needs {n} linked cards: you have {len(inv.linked_pairs())} linked pair(s)")
            status = "no"
        elif not any(not set(s) & busy for s in sets):
            status = "fits_other_plan"
            reasons.append("the cards it needs are in use by the current plan")
        dram = _num(topo.get("card_dram_gb"))
        if dram is None:
            unmeasured.append("card DRAM")
        else:
            usable = min((c.dram_usable_gb or 0) for c in inv.cards) if inv.cards else 0
            if usable and dram > usable:
                status, reasons = "no", reasons + [f"needs {dram:g} GB card DRAM, {usable:g} GB usable"]
    ram = _num(topo.get("host_ram_gb"))
    if ram is None:
        unmeasured.append("host RAM")
    elif ram > inv.host_ram_gb:
        status, reasons = "no", reasons + [f"needs {ram:g} GB host RAM, this box has {inv.host_ram_gb:g} GB"]
    if need_disk_gb is not None and disk_free_gb is not None and need_disk_gb > disk_free_gb:
        status, reasons = "no", reasons + [f"needs {need_disk_gb:g} GB on /data, {disk_free_gb:.0f} GB free"]
    fw = [c.firmware for c in inv.cards if c.firmware]
    ok = _min_ok(release.get("firmware"), fw[0] if fw else None)
    if ok is False:
        status, reasons = "no", reasons + [f"firmware {fw[0]} is older than {release.get('firmware')}"]
    boards = release.get("boards") or []
    if status in ("fits_now", "fits_other_plan") and n and boards and not all(c.board in boards for c in inv.cards):
        status = "untested"
        reasons.append(f"measured on {', '.join(boards)} only")
    return {"topology": topo.get("name"), "cards": n, "status": status, "reasons": reasons,
            "unmeasured": unmeasured}


def fit_release(entry: dict, release: dict, inv: Inventory, busy: set[int], disk_free_gb: float | None) -> dict:
    models_gb = sum(_num(m.get("size_gb")) or 0 for m in entry.get("models", []))
    topos = []
    for t in release.get("topologies", []):
        cache = _num((release.get("cache_gb") or {}).get(t.get("name")))
        need = models_gb + (cache or 0) if models_gb else None
        topos.append(fit_topology(t, release, inv, busy, disk_free_gb, need))
    order = ["fits_now", "fits_other_plan", "untested", "no"]
    best = min((t["status"] for t in topos), key=order.index, default="no")
    return {"status": best, "topologies": topos}


def matrix(entries: list[dict], inv_for: dict[int, Inventory], disk_free_gb: float | None) -> list[dict]:
    """'What runs on my box?': one row per plugin, columns 1/2/4 cards (plan section 7b)."""
    rows = []
    for e in entries:
        rel = latest(e)
        if not rel:
            continue
        cols = {}
        for n, inv in inv_for.items():
            ts = [t for t in rel.get("topologies", []) if int(t.get("cards", 0)) == n or
                  (int(t.get("cards", 0)) == 0 and n == 0)]
            if not ts:
                cols[str(n)] = {"status": "n/a"}
                continue
            res = [fit_topology(t, rel, inv, set(), disk_free_gb, None) for t in ts]
            order = ["fits_now", "fits_other_plan", "untested", "no"]
            cols[str(n)] = min(res, key=lambda r: order.index(r["status"]))
        rows.append({"id": e["id"], "name": e.get("name", e["id"]), "modality": e.get("modality"),
                     "columns": cols})
    return rows


def latest(entry: dict) -> dict | None:
    rels = [r for r in entry.get("releases", []) if not r.get("yanked")]
    if not rels:
        return None
    return max(rels, key=lambda r: _ver(r["version"]))
