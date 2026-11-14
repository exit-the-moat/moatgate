"""Hardware inventory: cards, the links between them (a graph), host CPU/RAM (plan section 4).

Fake mode builds a 1-, 2- or 4-card inventory. The real reader (tt-smi JSON snapshot) is a TODO for phase 1a/2:
it needs the cards. Links are stored as a graph so a 2-card workload can ask for "2 cards that are linked"; the
4-card cabling is an open question in the plan (section 11, item 8), so the fake 4-card default is two linked pairs
(``MOATGATE_FAKE_LINKS`` changes it, e.g. ``0-1,1-2,2-3,3-0`` for a ring).
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass, field

# Facts with a source (no number without a source):
P150A_USABLE_DRAM_GB = 33.9      # measured, Episode 0 (plan section 4, validation)
FAKE_HOST_RAM_GB = 62            # the server's `free -g`, 14 Nov 2026 (plan section 7b, hardware fit)
FAKE_HOST_CPU_THREADS = 16       # 8 cores / 16 threads (plan section 4, validation)


@dataclass
class Card:
    index: int
    board: str = "p150a"
    pcie: str = "unknown"
    dram_usable_gb: float | None = P150A_USABLE_DRAM_GB
    firmware: str | None = None
    temp_c: float | None = None
    enabled: bool = True


@dataclass
class Link:
    a: int
    b: int
    channels: int | None = None


@dataclass
class Inventory:
    cards: list[Card]
    links: list[Link]
    host_cpu_threads: int
    host_ram_gb: float
    fake: bool = False
    source: str = ""
    warnings: list[str] = field(default_factory=list)

    def card(self, i: int) -> Card | None:
        return next((c for c in self.cards if c.index == i), None)

    def linked(self, a: int, b: int) -> bool:
        return any({l.a, l.b} == {a, b} for l in self.links)

    def connected(self, cards: list[int]) -> bool:
        """All cards in the set reachable from each other over links inside the set."""
        if len(cards) <= 1:
            return True
        seen, todo = {cards[0]}, [cards[0]]
        s = set(cards)
        while todo:
            x = todo.pop()
            for l in self.links:
                for u, v in ((l.a, l.b), (l.b, l.a)):
                    if u == x and v in s and v not in seen:
                        seen.add(v)
                        todo.append(v)
        return seen == s

    def reset_group(self, card: int) -> list[int]:
        """Reset unit = all cards in the same linked group (plan section 4: per-card reset not tested yet)."""
        seen, todo = {card}, [card]
        while todo:
            x = todo.pop()
            for l in self.links:
                for u, v in ((l.a, l.b), (l.b, l.a)):
                    if u == x and v not in seen:
                        seen.add(v)
                        todo.append(v)
        return sorted(seen)

    def linked_pairs(self) -> list[tuple[int, int]]:
        return sorted({tuple(sorted((l.a, l.b))) for l in self.links})

    def to_dict(self) -> dict:
        d = asdict(self)
        d["linked_groups"] = sorted({tuple(self.reset_group(c.index)) for c in self.cards})
        return d


def _parse_links(spec: str, n: int) -> list[Link]:
    if spec == "auto":
        pairs = {1: [], 2: [(0, 1)], 4: [(0, 1), (2, 3)]}.get(n, [(i, i + 1) for i in range(0, n - 1, 2)])
    elif spec in ("", "none"):
        pairs = []
    else:
        pairs = [tuple(int(x) for x in p.split("-")) for p in spec.split(",") if p.strip()]
    return [Link(a, b, channels=4 if n == 2 else None) for a, b in pairs]


def fake_inventory(n_cards: int, links: str = "auto") -> Inventory:
    pcie = {0: "Gen3 x16", 1: "Gen3 x4"}  # the server today (channel notes, 2026-10-31)
    cards = [Card(index=i, pcie=pcie.get(i, "unknown"), firmware="19.15.0", temp_c=None) for i in range(n_cards)]
    return Inventory(cards=cards, links=_parse_links(links, n_cards), host_cpu_threads=FAKE_HOST_CPU_THREADS,
                     host_ram_gb=FAKE_HOST_RAM_GB, fake=True, source=f"fake inventory ({n_cards} cards)")


def host_ram_gb() -> float:
    """Total host RAM in GB (Linux /proc/meminfo, Windows GlobalMemoryStatusEx); 0.0 if unknown."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return round(int(line.split()[1]) / 1024 / 1024, 1)
    except OSError:
        pass
    if os.name == "nt":
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return round(st.ullTotalPhys / 1024 ** 3, 1)
    return 0.0


def detect_inventory() -> Inventory:
    """Real hardware. TODO(phase 1a/2, needs cards): read `tt-smi -s` JSON (board id, PCIe, DRAM, firmware) and the
    link graph; temperatures from tt-kmd hwmon sysfs if the p150a exposes them (plan section 2, telemetry)."""
    ram = host_ram_gb()
    cards: list[Card] = []
    warnings = []
    if os.path.isdir("/dev/tenstorrent"):
        for name in sorted(os.listdir("/dev/tenstorrent")):
            if name.isdigit():
                cards.append(Card(index=int(name), board="unknown", dram_usable_gb=None))
        warnings.append("card details and links not read yet (tt-smi reader is a TODO); links assumed absent")
    elif not shutil.which("tt-smi"):
        warnings.append("no /dev/tenstorrent and no tt-smi: no cards detected")
    return Inventory(cards=cards, links=[], host_cpu_threads=os.cpu_count() or 1, host_ram_gb=ram,
                     source="detected", warnings=warnings)


def apply_override(inv: Inventory, override_json: str | None) -> Inventory:
    """Admin override (e.g. "cable 2 unplugged", a disabled card): {"links": [[0,1]], "disabled": [3]}."""
    if not override_json:
        return inv
    o = json.loads(override_json)
    if "links" in o:
        inv.links = [Link(a, b) for a, b in o["links"]]
    for i in o.get("disabled", []):
        c = inv.card(i)
        if c:
            c.enabled = False
    inv.source += " + admin override"
    return inv
