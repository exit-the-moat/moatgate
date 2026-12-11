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
    elif spec == "ring":
        pairs = [(0, 1)] if n == 2 else ([(i, (i + 1) % n) for i in range(n)] if n >= 3 else [])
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


def _read_hwmon_sensors() -> list[dict]:
    """Read real Tenstorrent temperatures/power from Linux /sys/class/hwmon if exposed by tt-kmd."""
    from pathlib import Path
    hwmon_root = Path("/sys/class/hwmon")
    if not hwmon_root.is_dir():
        return []
    out = []
    for d in sorted(hwmon_root.iterdir()):
        try:
            name = (d / "name").read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if "tenstorrent" not in name and "blackhole" not in name and "wormhole" not in name:
            continue
        entry: dict = {"hwmon": d.name, "name": name}
        for f, key, scale in (("temp1_input", "temp_c", 1000.0), ("power1_input", "power_w", 1_000_000.0),
                              ("power1_average", "power_w", 1_000_000.0)):
            if key in entry:
                continue
            p = d / f
            if p.is_file():
                try:
                    entry[key] = round(int(p.read_text().strip()) / scale, 1)
                except (OSError, ValueError):
                    pass
        fan_p = d / "fan1_input"
        if fan_p.is_file():
            try:
                entry["fan_rpm"] = int(fan_p.read_text().strip())
            except (OSError, ValueError):
                pass
        out.append(entry)
    return out


def _parse_ttsmi_snapshot(raw: str) -> tuple[list[Card], list[Link], str | None]:
    """Parse ``tt-smi -s`` JSON output into Cards and Links when available."""
    data = json.loads(raw)
    devs = data.get("device_info") or data.get("devices") or []
    cards: list[Card] = []
    for idx, d in enumerate(devs):
        bi = d.get("board_info") or d
        board_raw = str(bi.get("board_type") or bi.get("board") or "unknown").lower()
        board = "p150a" if "p150" in board_raw else board_raw
        pcie_raw = bi.get("pcie_status") or bi.get("pcie")
        if pcie_raw:
            pcie = str(pcie_raw).strip()
        elif bi.get("pcie_speed") is not None and bi.get("pcie_width") is not None:
            pcie = f"Gen{bi['pcie_speed']} x{str(bi['pcie_width']).strip()}"
        else:
            pcie = "unknown"
        fw = bi.get("fw_version") or bi.get("firmware") or (d.get("firmwares") or {}).get("fw_bundle_version")
        tel = d.get("telemetry") or {}
        temp = tel.get("asic_temperature") or tel.get("temp_c")
        try:
            temp_f = float(str(temp).strip().split()[0]) if temp is not None else None
        except ValueError:
            temp_f = None
        dram = P150A_USABLE_DRAM_GB if board == "p150a" else None
        cards.append(Card(index=int(bi.get("device_id", idx)), board=board, pcie=pcie,
                          dram_usable_gb=dram, firmware=str(fw) if fw else None, temp_c=temp_f))
    links: list[Link] = []
    seen_pairs: set[tuple[int, int]] = set()
    for c in cards:
        d = devs[c.index] if c.index < len(devs) else {}
        for conn in d.get("connected_devices") or d.get("ethernet_links") or []:
            peer = conn.get("remote_device_id") if isinstance(conn, dict) else None
            if isinstance(peer, int) and peer != c.index:
                pair = (min(c.index, peer), max(c.index, peer))
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    links.append(Link(pair[0], pair[1]))
    return cards, links, None


def detect_inventory() -> Inventory:
    """Real hardware: read ``tt-smi -s`` JSON + hwmon sensors when available, falling back to /dev/tenstorrent."""
    import subprocess
    ram = host_ram_gb()
    cards: list[Card] = []
    links: list[Link] = []
    warnings: list[str] = []
    source = "detected"
    has_dev = os.path.isdir("/dev/tenstorrent")
    ttsmi = shutil.which("tt-smi")
    if has_dev and ttsmi:
        try:
            p = subprocess.run([ttsmi, "-s"], capture_output=True, text=True, timeout=15)
            if p.returncode == 0 and p.stdout.strip():
                cards, links, err = _parse_ttsmi_snapshot(p.stdout)
                if err:
                    warnings.append(err)
                source = "tt-smi -s"
        except Exception as e:  # noqa: BLE001
            warnings.append(f"tt-smi -s failed ({type(e).__name__}); falling back to /dev/tenstorrent")
    if not cards and has_dev:
        for name in sorted(os.listdir("/dev/tenstorrent")):
            if name.isdigit():
                cards.append(Card(index=int(name), board="unknown", dram_usable_gb=None))
        warnings.append("card details and links not read from tt-smi; links assumed absent")
    elif not cards and not ttsmi:
        warnings.append("no /dev/tenstorrent and no tt-smi: no cards detected")
    hwmon = _read_hwmon_sensors()
    for c, hm in zip(cards, hwmon):
        if c.temp_c is None and "temp_c" in hm:
            c.temp_c = hm["temp_c"]
    return Inventory(cards=cards, links=links, host_cpu_threads=os.cpu_count() or 1, host_ram_gb=ram,
                     source=source, warnings=warnings)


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
