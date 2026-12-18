"""Card telemetry history sampler and host system health collector."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .inventory import _parse_ttsmi_snapshot, _read_hwmon_sensors, match_hwmon_to_cards

if TYPE_CHECKING:
    from ..core import Core


def _parse_meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            parts = line.split(":", 1)
            if len(parts) != 2:
                continue
            vals = parts[1].strip().split()
            if vals and vals[0].isdigit():
                out[parts[0].strip()] = int(vals[0])  # KiB
    except OSError:
        pass
    return out


def host_health(core: Core) -> dict:
    """Collect real host CPU, RAM, disk, kernel, and Tenstorrent /dev/tenstorrent + hugepage stats."""
    s = core.settings
    du = shutil.disk_usage(s.data_dir)
    models_target = s.models_dir
    while not models_target.exists() and models_target.parent != models_target:
        models_target = models_target.parent
    models_resolved = models_target.resolve()
    du_models = shutil.disk_usage(models_resolved)
    ram_total_gb = 0.0
    ram_avail_gb = 0.0
    swap_total_gb = 0.0
    swap_used_gb = 0.0
    hugepages_total = None
    hugepages_free = None
    uptime_s: float | None = None
    load_avg: list[float] | None = None

    mem = _parse_meminfo()
    if mem:
        ram_total_gb = round(mem.get("MemTotal", 0) / 1024 / 1024, 2)
        avail_kib = mem.get("MemAvailable", mem.get("MemFree", 0))
        ram_avail_gb = round(avail_kib / 1024 / 1024, 2)
        st_kib = mem.get("SwapTotal", 0)
        sf_kib = mem.get("SwapFree", 0)
        swap_total_gb = round(st_kib / 1024 / 1024, 2)
        swap_used_gb = round(max(0, st_kib - sf_kib) / 1024 / 1024, 2)
        if "HugePages_Total" in mem:
            hugepages_total = mem["HugePages_Total"]
            hugepages_free = mem.get("HugePages_Free", 0)
        hugetlb_gb = round(mem.get("Hugetlb", 0) / 1024 / 1024, 2) if "Hugetlb" in mem else None
    else:
        hugetlb_gb = None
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
            ram_total_gb = round(st.ullTotalPhys / 1024 ** 3, 2)
            ram_avail_gb = round(st.ullAvailPhys / 1024 ** 3, 2)

    try:
        raw_up = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
        uptime_s = round(float(raw_up), 1)
    except (OSError, ValueError, IndexError):
        pass

    if hasattr(os, "getloadavg"):
        try:
            load_avg = [round(x, 2) for x in os.getloadavg()]
        except OSError:
            load_avg = None

    hp1g_dir = Path("/sys/kernel/mm/hugepages/hugepages-1048576kB")
    hp1g_total = None
    hp1g_free = None
    try:
        if hp1g_dir.is_dir():
            hp1g_total = int((hp1g_dir / "nr_hugepages").read_text(encoding="utf-8").strip())
            hp1g_free = int((hp1g_dir / "free_hugepages").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pass
    hugepages_1g_dir = Path("/dev/hugepages-1G").is_dir()

    dev_dir = Path("/dev/tenstorrent")
    tt_devs = sorted(p.name for p in dev_dir.iterdir()) if dev_dir.is_dir() else []
    inv = core.inventory()
    actual = core.controller.actual
    running = sum(1 for i in actual.values() if i.state == "ready")
    active_jobs = sum(1 for j in core.jobs.list(limit=100) if j.get("status") in ("queued", "running"))

    return {
        "platform": platform.platform(),
        "hostname": platform.node(),
        "fake": s.fake,
        "cpu_threads": os.cpu_count() or inv.host_cpu_threads,
        "load_avg": load_avg,
        "uptime_s": uptime_s,
        "ram_total_gb": ram_total_gb or inv.host_ram_gb,
        "ram_used_gb": round(max(0.0, (ram_total_gb or inv.host_ram_gb) - ram_avail_gb), 2) if ram_total_gb else None,
        "ram_avail_gb": ram_avail_gb or None,
        "swap_total_gb": swap_total_gb,
        "swap_used_gb": swap_used_gb,
        "hugepages_total": hugepages_total,
        "hugepages_free": hugepages_free,
        "hugepages_1g_total": hp1g_total,
        "hugepages_1g_free": hp1g_free,
        "hugetlb_gb": hugetlb_gb,
        "hugepages_1g_dir": hugepages_1g_dir,
        "disk": {
            "path": str(s.data_dir),
            "total_gb": round(du.total / 1024 ** 3, 2),
            "used_gb": round(du.used / 1024 ** 3, 2),
            "free_gb": round(du.free / 1024 ** 3, 2),
            "pct_used": round(du.used / du.total * 100.0, 1) if du.total else 0.0,
        },
        "models_disk": {
            "path": str(models_resolved),
            "total_gb": round(du_models.total / 1024 ** 3, 2),
            "used_gb": round(du_models.used / 1024 ** 3, 2),
            "free_gb": round(du_models.free / 1024 ** 3, 2),
            "pct_used": round(du_models.used / du_models.total * 100.0, 1) if du_models.total else 0.0,
        },
        "tenstorrent": {
            "dev_present": dev_dir.is_dir(),
            "device_nodes": tt_devs,
            "cards_count": len(inv.cards),
            "ttsmi_present": bool(shutil.which("tt-smi")),
        },
        "control_plane": {
            "ready_instances": running,
            "total_instances": len(actual),
            "active_jobs": active_jobs,
            "telemetry_paused": core.telemetry.is_paused,
            "paused_until": core.telemetry.paused_until,
        },
        "ts": time.time(),
    }


def _read_live_card_metrics(card_indices: list[int] | int, fake: bool) -> dict[int, dict]:
    """Read live per-card telemetry from hwmon + tt-smi -s on real hosts. Fake mode keeps None."""
    indices = list(range(card_indices)) if isinstance(card_indices, int) else list(card_indices)
    out: dict[int, dict] = {
        i: {"temp_c": None, "power_w": None, "ddr_used_gb": None, "ddr_total_gb": None, "aiclk_mhz": None}
        for i in indices
    }
    if fake:
        return out
    hwmon_map = match_hwmon_to_cards(indices, _read_hwmon_sensors())
    for idx, hm in hwmon_map.items():
        if idx in out:
            out[idx]["temp_c"] = hm.get("temp_c")
            out[idx]["power_w"] = hm.get("power_w")
            if "fan_rpm" in hm:
                out[idx]["fan_rpm"] = hm["fan_rpm"]
    ttsmi = shutil.which("tt-smi")
    if os.path.isdir("/dev/tenstorrent") and ttsmi:
        try:
            p = subprocess.run([ttsmi, "-s"], capture_output=True, text=True, timeout=10)
            if p.returncode == 0 and p.stdout.strip():
                data = json.loads(p.stdout)
                devs = data.get("device_info") or data.get("devices") or []
                cards, _, _ = _parse_ttsmi_snapshot(p.stdout)
                for c, d in zip(cards, devs):
                    slot = out.setdefault(c.index, {})
                    if c.temp_c is not None:
                        slot["temp_c"] = c.temp_c
                    slot.setdefault("ddr_total_gb", c.dram_usable_gb)
                    tel = d.get("telemetry") or {}
                    for src_k, dst_k in (("power", "power_w"), ("board_power", "power_w"), ("tdp", "power_w"),
                                         ("aiclk", "aiclk_mhz"), ("ddr_used_gb", "ddr_used_gb")):
                        v = tel.get(src_k)
                        if v is not None and slot.get(dst_k) is None:
                            try:
                                val = float(str(v).strip().split()[0])
                                slot[dst_k] = int(val) if dst_k == "aiclk_mhz" else val
                            except ValueError:
                                pass
        except Exception:  # noqa: BLE001
            pass
    return out


class TelemetrySampler:
    """Periodic hardware telemetry recorder with pause-on-reset and SQLite ring retention."""

    def __init__(self, core: Core, interval_s: float = 15.0, retention_hours: float = 24.0):
        self.core = core
        self.interval_s = interval_s
        self.retention_hours = retention_hours
        self.paused_until: float = 0.0
        self.latest: dict[int, dict] = {}
        self._task: asyncio.Task | None = None
        self._stop = False

    @property
    def is_paused(self) -> bool:
        return time.time() < self.paused_until

    def pause(self, seconds: float = 60.0) -> dict:
        self.paused_until = max(self.paused_until, time.time() + max(1.0, float(seconds)))
        return {"paused": True, "paused_until": self.paused_until}

    def resume(self) -> dict:
        self.paused_until = 0.0
        return {"paused": False, "paused_until": 0.0}

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop = False
            self._task = asyncio.create_task(self._loop(), name="telemetry-sampler")

    def shutdown(self) -> None:
        self._stop = True
        if self._task and not self._task.done():
            self._task.cancel()

    async def _loop(self) -> None:
        while not self._stop:
            try:
                if not self.is_paused and not self.core.controller.busy:
                    await asyncio.to_thread(self.sample_once)
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.sleep(self.interval_s)
            except asyncio.CancelledError:
                return

    def sample_once(self) -> list[dict]:
        """Take one telemetry sample across all known cards and store it in SQLite."""
        now = time.time()
        inv = self.core.inventory()
        metrics = _read_live_card_metrics([c.index for c in inv.cards], self.core.settings.fake)
        actual = self.core.controller.actual
        card_to_inst: dict[int, tuple[str, str]] = {}
        for iid, inst in actual.items():
            for cid in inst.cards:
                card_to_inst[cid] = (iid, inst.state)

        rows: list[dict] = []
        for c in inv.cards:
            m = metrics.get(c.index, {})
            iid, state = card_to_inst.get(c.index, (None, "idle"))
            ddr_used = m.get("ddr_used_gb")
            if ddr_used is None and iid and iid in actual:
                # Report the declared topology footprint when live DDR counters aren't available.
                inst = actual[iid]
                if inst.topology.cards and isinstance(inst.topology.card_dram_gb, (int, float)):
                    ddr_used = round(float(inst.topology.card_dram_gb), 2)
            row = {
                "ts": now,
                "card": c.index,
                "temp_c": m.get("temp_c", c.temp_c),
                "power_w": m.get("power_w"),
                "ddr_used_gb": ddr_used,
                "ddr_total_gb": m.get("ddr_total_gb") or c.dram_usable_gb,
                "aiclk_mhz": m.get("aiclk_mhz"),
                "instance_id": iid,
                "state": state,
            }
            self.latest[c.index] = row
            rows.append(row)
            self.core.db.execute(
                "INSERT INTO telemetry_history(ts,card,temp_c,power_w,ddr_used_gb,ddr_total_gb,"
                "aiclk_mhz,instance_id,state) VALUES(?,?,?,?,?,?,?,?,?)",
                (now, row["card"], row["temp_c"], row["power_w"], row["ddr_used_gb"], row["ddr_total_gb"],
                 row["aiclk_mhz"], row["instance_id"], row["state"]),
            )
        cutoff = now - self.retention_hours * 3600.0
        self.core.db.execute("DELETE FROM telemetry_history WHERE ts < ?", (cutoff,))
        return rows

    def history(self, card: int | None = None, minutes: int = 60, limit: int = 300) -> list[dict]:
        cutoff = time.time() - max(1, minutes) * 60.0
        if card is None:
            return [dict(r) for r in self.core.db.all(
                "SELECT ts,card,temp_c,power_w,ddr_used_gb,ddr_total_gb,aiclk_mhz,instance_id,state "
                "FROM telemetry_history WHERE ts >= ? ORDER BY ts DESC LIMIT ?",
                (cutoff, min(max(1, limit), 2000)),
            )]
        return [dict(r) for r in self.core.db.all(
            "SELECT ts,card,temp_c,power_w,ddr_used_gb,ddr_total_gb,aiclk_mhz,instance_id,state "
            "FROM telemetry_history WHERE card=? AND ts >= ? ORDER BY ts DESC LIMIT ?",
            (card, cutoff, min(max(1, limit), 2000)),
        )]


def diagnose_cards(core: Core, reset_probe: bool = False) -> dict:
    """Run non-destructive hardware diagnostics (PCIe, firmware, hugepages, links, tt-smi)."""
    inv = core.refresh_inventory()
    health = host_health(core)
    checks: list[dict] = []

    checks.append({
        "name": "cards_detected",
        "ok": len(inv.cards) > 0,
        "detail": f"{len(inv.cards)} card(s) detected ({inv.source})",
    })

    # PCIe width/generation warnings (Channel reality check: Gen3 x1/x2/x4 warning vs x16)
    import re
    for c in inv.cards:
        pcie_warn = bool(re.search(r"\bx[124]\b", c.pcie.lower()))
        checks.append({
            "name": f"card_{c.index}_pcie_fw",
            "ok": c.enabled and not pcie_warn,
            "detail": f"card {c.index} ({c.board}): pcie={c.pcie}, fw={c.firmware or 'unknown'}"
                      + (" [reduced PCIe width]" if pcie_warn else ""),
        })

    # Link connectivity check
    checks.append({
        "name": "card_links",
        "ok": len(inv.cards) <= 1 or len(inv.links) > 0,
        "detail": f"{len(inv.links)} link(s): {[(l.a, l.b) for l in inv.links]}",
    })

    # Hugepages check on real Linux hosts (supports 2MB and 1GB Tenstorrent hugepages)
    if not core.settings.fake and (health.get("hugepages_total") is not None or health.get("hugepages_1g_total") is not None):
        hp2_tot = health.get("hugepages_total") or 0
        hp1g_tot = health.get("hugepages_1g_total") or 0
        ht_gb = health.get("hugetlb_gb") or 0
        hp_dir = bool(health.get("hugepages_1g_dir"))
        hp_ok = hp2_tot > 0 or hp1g_tot > 0 or ht_gb > 0 or hp_dir
        checks.append({
            "name": "hugepages",
            "ok": hp_ok,
            "detail": f"1G={hp1g_tot} (free {health.get('hugepages_1g_free')}), Hugetlb={ht_gb} GB, 2M={hp2_tot}",
        })

    # Disk headroom check
    disk_free = health["disk"]["free_gb"]
    checks.append({
        "name": "disk_headroom",
        "ok": disk_free >= 10.0,
        "detail": f"{disk_free} GB free on {health['disk']['path']}",
    })

    overall_ok = all(ch["ok"] for ch in checks)
    report = {
        "ok": overall_ok,
        "fake": core.settings.fake,
        "cards": [c.__dict__ for c in inv.cards],
        "links": [(l.a, l.b) for l in inv.links],
        "checks": checks,
        "recommendations": [
            ch["detail"] for ch in checks if not ch["ok"]
        ],
        "reset_probe_requested": reset_probe,
        "ts": time.time(),
    }
    core.db.event("cards.diagnose", {"ok": overall_ok, "cards": len(inv.cards)})
    return report
