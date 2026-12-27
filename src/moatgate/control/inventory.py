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
    device_node: str | None = None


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


def _parse_links(spec: str, n: int, card_ids: list[int] | None = None) -> list[Link]:
    ids = list(card_ids) if card_ids is not None else list(range(n))
    spec_norm = spec.strip().lower()
    if spec_norm == "auto":
        if n == 1:
            pairs = []
        elif n == 2:
            pairs = [(ids[0], ids[1])]
        elif n == 4:
            pairs = [(ids[0], ids[1]), (ids[2], ids[3])]
        else:
            pairs = [(ids[i], ids[i + 1]) for i in range(0, len(ids) - 1, 2)]
    elif spec_norm in ("pair", "pairs"):
        pairs = [(ids[i], ids[i + 1]) for i in range(0, len(ids) - 1, 2)]
    elif spec_norm == "ring":
        pairs = [(ids[0], ids[1])] if len(ids) == 2 else (
            [(ids[i], ids[(i + 1) % len(ids)]) for i in range(len(ids))] if len(ids) >= 3 else []
        )
    elif spec_norm in ("", "none"):
        pairs = []
    else:
        links_out: list[Link] = []
        default_ch = 4 if len(ids) == 2 else None
        for p in spec.split(","):
            tok = p.strip()
            if not tok or "-" not in tok:
                continue
            ch = default_ch
            if ":" in tok:
                tok, suf = tok.split(":", 1)
                suf = suf.strip().lower()
                if suf.isdigit():
                    ch = int(suf)
                elif suf.endswith("c") and suf[:-1].isdigit():
                    ch = int(suf[:-1])
                else:
                    raise ValueError(f"invalid link suffix in {p.strip()!r}")
            a_s, b_s = tok.split("-", 1)
            links_out.append(Link(int(a_s.strip()), int(b_s.strip()), channels=ch))
        return links_out
    return [Link(a, b, channels=4 if len(ids) == 2 else None) for a, b in pairs]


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
    # Map PCI device sysfs path -> tenstorrent card index (if /sys/class/tenstorrent exists)
    pci_to_card: dict[str, int] = {}
    tt_class = Path("/sys/class/tenstorrent")
    if tt_class.is_dir():
        for td in sorted(tt_class.iterdir()):
            tail = td.name.split("!")[-1]
            if not tail.isdigit():
                continue
            try:
                pci_to_card[str((td / "device").resolve())] = int(tail)
            except OSError:
                continue
    out = []
    for d in sorted(hwmon_root.iterdir()):
        try:
            name = (d / "name").read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if "tenstorrent" not in name and "blackhole" not in name and "wormhole" not in name:
            continue
        entry: dict = {"hwmon": d.name, "name": name}
        try:
            dev_real = str((d / "device").resolve())
            if dev_real in pci_to_card:
                entry["card_index"] = pci_to_card[dev_real]
        except OSError:
            pass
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


def match_hwmon_to_cards(card_indices: list[int], hwmon: list[dict]) -> dict[int, dict]:
    """Match hwmon entries to card indices by explicit PCI/sysfs card_index first, then positional fallback."""
    mapped: dict[int, dict] = {}
    unmatched_hwmon: list[dict] = []
    idx_set = set(card_indices)
    for hm in hwmon:
        ci = hm.get("card_index")
        if isinstance(ci, int) and ci in idx_set and ci not in mapped:
            mapped[ci] = hm
        else:
            unmatched_hwmon.append(hm)
    remaining_cards = [ci for ci in card_indices if ci not in mapped]
    for ci, hm in zip(remaining_cards, unmatched_hwmon):
        mapped[ci] = hm
    return mapped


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
    for c, d in zip(cards, devs):
        for conn in d.get("connected_devices") or d.get("ethernet_links") or []:
            peer = conn.get("remote_device_id") if isinstance(conn, dict) else None
            if isinstance(peer, int) and peer != c.index:
                pair = (min(c.index, peer), max(c.index, peer))
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    links.append(Link(pair[0], pair[1]))
    return cards, links, None


def detect_inventory(card_links: str | None = None) -> Inventory:
    """Real hardware: read ``tt-smi -s`` JSON + hwmon sensors when available, falling back to /dev/tenstorrent.

    ``MOATGATE_CARD_LINKS`` (or ``card_links`` arg) supplies the Ethernet link topology (e.g. ``ring``, ``pair``,
    ``0-1,1-2``) when ``tt-smi -s`` omits physical QSFP-DD links on Blackhole.
    """
    import subprocess
    ram = host_ram_gb()
    cards: list[Card] = []
    links: list[Link] = []
    warnings: list[str] = []
    source = "detected"
    has_dev = os.path.isdir("/dev/tenstorrent")
    dev_nodes = sorted(
        (int(name) for name in os.listdir("/dev/tenstorrent") if name.isdigit())
    ) if has_dev else []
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
        for idx, dev_id in enumerate(dev_nodes):
            cards.append(Card(index=idx, board="unknown", dram_usable_gb=None,
                              device_node=f"/dev/tenstorrent/{dev_id}"))
        warnings.append("card details and links not read from tt-smi; links assumed absent")
    elif cards and len(dev_nodes) == len(cards):
        for c, dev_id in zip(cards, dev_nodes):
            c.device_node = f"/dev/tenstorrent/{dev_id}"
    elif not cards and not ttsmi:
        warnings.append("no /dev/tenstorrent and no tt-smi: no cards detected")
    hwmon_map = match_hwmon_to_cards([c.index for c in cards], _read_hwmon_sensors())
    for c in cards:
        hm = hwmon_map.get(c.index)
        if hm and c.temp_c is None and "temp_c" in hm:
            c.temp_c = hm["temp_c"]
    link_spec = (card_links if card_links is not None else os.environ.get("MOATGATE_CARD_LINKS", "")).strip()
    if link_spec and len(cards) >= 2:
        try:
            links = _parse_links(link_spec, len(cards), [c.index for c in cards])
            source += f" + MOATGATE_CARD_LINKS={link_spec}"
        except ValueError:
            warnings.append(f"ignored invalid MOATGATE_CARD_LINKS={link_spec!r}")
    return Inventory(cards=cards, links=links, host_cpu_threads=os.cpu_count() or 1, host_ram_gb=ram,
                     source=source, warnings=warnings)


def apply_override(inv: Inventory, override_json: str | None) -> Inventory:
    """Admin override (e.g. "cable 2 unplugged", a disabled card): {"links": [[0,1]], "disabled": [3]}."""
    if not override_json:
        return inv
    try:
        o = json.loads(override_json)
    except (ValueError, TypeError):
        inv.warnings.append("ignored malformed inventory_override JSON")
        return inv
    if not isinstance(o, dict):
        inv.warnings.append("ignored malformed inventory_override (expected JSON object)")
        return inv
    applied = False
    if "links" in o and o["links"] is not None:
        raw_links = o["links"]
        if isinstance(raw_links, list):
            parsed_links: list[Link] = []
            bad = 0
            for item in raw_links:
                if (
                    isinstance(item, (list, tuple))
                    and len(item) == 2
                    and isinstance(item[0], int)
                    and not isinstance(item[0], bool)
                    and isinstance(item[1], int)
                    and not isinstance(item[1], bool)
                    and item[0] != item[1]
                ):
                    parsed_links.append(Link(item[0], item[1]))
                else:
                    bad += 1
            if bad:
                inv.warnings.append(f"ignored {bad} malformed link entry(ies) in inventory_override")
            inv.links = parsed_links
            applied = True
        else:
            inv.warnings.append("ignored malformed links field in inventory_override")
    if "disabled" in o and o["disabled"] is not None:
        raw_dis = o["disabled"]
        if isinstance(raw_dis, list):
            for i in raw_dis:
                if isinstance(i, int) and not isinstance(i, bool):
                    c = inv.card(i)
                    if c:
                        c.enabled = False
            applied = True
        else:
            inv.warnings.append("ignored malformed disabled field in inventory_override")
    if applied:
        inv.source += " + admin override"
    return inv
