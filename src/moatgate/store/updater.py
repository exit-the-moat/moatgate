"""Moatgate self-update through the host helper (plan sections 7b and 7c).

The container can't replace itself and gets no engine socket. It asks the host helper, through two files on /data:

- ``/data/control/update-request`` (written by Moatgate, atomically):
  ``{"id", "action": "update"|"rollback", "version", "digest", "backup", "requested", "reapply_plan"}``
- ``/data/control/update-result`` (written by the helper):
  ``{"id", "status": "updated"|"rolled_back"|"failed"|"refused", "version", "detail", "log_tail", "finished"}``
- ``/data/control/helper.json`` (written by the helper at start, periodically, and after each run):
  ``{"engine": "podman"|"docker"|"fake", "version", "mode": "oneshot"|"loop"|"fake", "heartbeat"}``

The helper verifies the digest against the minisign-signed ``releases.yaml`` of the index, checks that the backup
exists, pulls, switches, health-checks, and rolls back (image + DB backup) on failure. See docs/host-helper-protocol.md.
In fake mode an in-process fake helper answers (``MOATGATE_FAKE_HELPER=0`` turns it off, e.g. to test the real
helper script against a fake-mode container).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path

from .. import SUPPORTED_PLUGIN_APIS, __version__
from ..errors import APIError
from .fit import _ver

log = logging.getLogger("moatgate.updater")
HELPER_HEARTBEAT_MAX_AGE_S = 60.0
HELPER_ONESHOT_HEARTBEAT_MAX_AGE_S = 150.0


def atomic_write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class Updater:
    def __init__(self, core):
        self.core = core
        self.s = core.settings
        self.ctl_dir = self.s.control_dir
        self.req = self.ctl_dir / "update-request"
        self.res = self.ctl_dir / "update-result"
        self.helper_file = self.ctl_dir / "helper.json"
        self.state: dict = {"phase": "idle"}
        self._fake_task: asyncio.Task | None = None
        self._job: asyncio.Task | None = None
        self.version = os.environ.get("MOATGATE_VERSION_OVERRIDE", __version__)

    async def start(self) -> None:
        if self.s.fake and os.environ.get("MOATGATE_FAKE_HELPER", "1") == "1":
            self._fake_task = asyncio.create_task(fake_helper_loop(self.ctl_dir, self))

    async def shutdown(self) -> None:
        for t in (self._fake_task, self._job):
            if t:
                t.cancel()

    def _helper_max_age_s(self, mode: str = "") -> float:
        if mode == "oneshot":
            try:
                return max(
                    5.0,
                    float(
                        os.environ.get(
                            "MOATGATE_HELPER_ONESHOT_MAX_AGE_S",
                            str(HELPER_ONESHOT_HEARTBEAT_MAX_AGE_S),
                        )
                    ),
                )
            except ValueError:
                return HELPER_ONESHOT_HEARTBEAT_MAX_AGE_S
        try:
            return max(5.0, float(os.environ.get("MOATGATE_HELPER_MAX_AGE_S", str(HELPER_HEARTBEAT_MAX_AGE_S))))
        except ValueError:
            return HELPER_HEARTBEAT_MAX_AGE_S

    def helper(self) -> dict | None:
        try:
            data = json.loads(self.helper_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        hb = data.get("heartbeat")
        if isinstance(hb, bool) or not isinstance(hb, (int, float)):
            return None
        mode = str(data.get("mode") or "").strip().lower()
        # Systemd PathExists=update-request helpers run in "oneshot" mode (refreshed every 30 s
        # by moatgate-helper-heartbeat.timer); enforce a wider max age (default 150 s, 5x timer,
        # env-overridable via MOATGATE_HELPER_ONESHOT_MAX_AGE_S) so dead/uninstalled helpers are
        # still rejected. Continuous helpers (loop/fake/legacy) must heartbeat within 60 s.
        age = time.time() - float(hb)
        if age > self._helper_max_age_s(mode):
            return None
        return data

    def last_result(self) -> dict | None:
        try:
            return json.loads(self.res.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def status(self) -> dict:
        releases = self.core.store.index.releases() if self.core.store else []
        newer = sorted([r for r in releases if _ver(r["version"]) > _ver(self.version) and not r.get("yanked")],
                       key=lambda r: _ver(r["version"]), reverse=True)
        out = {"current": self.version, "available": [], "helper": self.helper(), "last_result": self.last_result(),
               "state": self.state, "manual_commands": self.manual_commands(newer[0] if newer else None),
               "backups": self.backups()}
        for r in newer:
            out["available"].append({**r, "impact": self.impact(r)})
        return out

    def impact(self, rel: dict) -> dict:
        lo, hi = rel.get("plugin_api_min", 1), rel.get("plugin_api_max", 1)
        incompatible = [p.id for p in self.core.registry.plugins.values()
                        if not lo <= p.manifest.requires.plugin_api <= hi]
        base_change = rel.get("tt_metal") and rel.get("tt_metal") != os.environ.get("MOATGATE_TT_METAL", "")
        rebuild = []
        if base_change:
            for p in self.core.registry.plugins.values():
                for t in p.manifest.topologies:
                    if t.cards:
                        secs, src = self.core.controller.expected_load_s(p.id, t.name)
                        rebuild.append({"plugin": p.id, "topology": t.name, "expected_s": secs, "source": src})
        return {"incompatible_plugins": incompatible, "base_image_change": bool(base_change),
                "cache_rebuilds": rebuild, "db_migrations": rel.get("db_migrations", "unknown")}

    def manual_commands(self, rel: dict | None) -> dict:
        if not rel:
            return {}
        d = rel.get("image_digest", "<digest>")
        img = f"ghcr.io/exit-the-moat/moatgate@{d}"
        return {
            "podman": [f"sed -i 's|^Image=.*|Image={img}|' /etc/containers/systemd/moatgate.container",
                       "systemctl daemon-reload", "systemctl restart moatgate"],
            "docker": [f"sed -i 's|^MOATGATE_IMAGE=.*|MOATGATE_IMAGE={img}|' .env",
                       "docker compose pull", "docker compose up -d --wait"],
        }

    def backups(self) -> list[dict]:
        out = []
        if self.s.backups_dir.is_dir():
            for d in sorted(self.s.backups_dir.iterdir(), reverse=True):
                info = d / "backup.json"
                if info.is_file():
                    out.append(json.loads(info.read_text(encoding="utf-8")))
        return out[:20]

    def backup(self, reason: str) -> Path:
        """SQLite online backup + config + the list of installed plugin versions (plan section 7b, step 4)."""
        ts = time.strftime("%Y%m%d-%H%M%S")
        d = self.s.backups_dir / ts
        d.mkdir(parents=True, exist_ok=True)
        self.core.db.backup_to(d / "moatgate.sqlite")
        plugins = [{"id": p.id, "version": p.manifest.version, "source": p.source}
                   for p in self.core.registry.plugins.values()]
        info = {"time": ts, "path": str(d), "reason": reason, "version": self.version, "plugins": plugins,
                "plan": self.core.controller.current_plan.model_dump() if self.core.controller.current_plan else None}
        (d / "backup.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
        return d

    async def request(self, version: str, action: str, reapply_plan: bool, when: str, principal: str) -> dict:
        if self.state.get("phase") not in ("idle", "done", "failed"):
            raise APIError(409, "invalid_request_error", f"an update is already in progress ({self.state['phase']})")
        releases = self.core.store.index.releases() if self.core.store else []
        rel = next((r for r in releases if r["version"] == version), None)
        if not rel:
            raise APIError(404, "not_found_error", f"release {version} is not in the signed release list")
        if rel.get("yanked"):
            raise APIError(400, "invalid_request_error", f"release {version} is yanked")
        if not self.helper():
            raise APIError(409, "invalid_request_error", "no host helper answered; run the manual commands shown, or "
                                                         "install the helper (deploy/install.sh)")
        rid = uuid.uuid4().hex[:12]
        self.state = {"phase": "queued", "id": rid, "version": version, "action": action, "when": when}
        self.core.db.event("update.request", {"id": rid, "version": version, "action": action}, principal)
        self._job = asyncio.create_task(self._run(rid, rel, action, reapply_plan, when))
        return self.state

    async def _run(self, rid: str, rel: dict, action: str, reapply: bool, when: str) -> None:
        stopped_workloads = False
        should_reapply = False
        try:
            if when == "idle":
                self.state["phase"] = "waiting_for_idle"
                while any(i.inflight for i in self.core.controller.actual.values()) or self.core.controller.busy:
                    await asyncio.sleep(1)
            self.state["phase"] = "draining"
            stopped = await self.core.controller.stop_all(f"update to {rel['version']}")
            stopped_workloads = True
            self.state["stopped"] = stopped
            self.state["phase"] = "backup"
            b = self.backup(f"before {action} to {rel['version']}")
            self.state["backup"] = str(b)
            self.state["phase"] = "waiting_for_helper"
            # Do NOT unlink self.res here: inside sticky 1775 $DATA/control, update-result is owned by root
            # (written by moatgate-helper.sh), so unlinking it as the unprivileged moatgate user raises EPERM.
            # Instead, match results strictly by request id (rid) and let the host helper clear/replace update-result.
            atomic_write(self.req, {"id": rid, "action": action, "version": rel["version"],
                                    "digest": rel.get("image_digest"), "backup": str(b), "requested": time.time(),
                                    "reapply_plan": reapply})
            # A real update restarts this container; the new one reads update-result at start. In fake mode (or if
            # the helper refuses before restarting) we see the result here.
            for _ in range(3600):
                r = self.last_result()
                if r and r.get("id") == rid and r.get("status") != "switching":
                    status = r.get("status")
                    self.state.update(phase="done" if status in ("updated", "rolled_back") else "failed",
                                      result=r)
                    self.core.db.event("update.result", r)
                    if status == "updated":
                        should_reapply = bool(reapply and self.s.fake)
                    elif status == "rolled_back":
                        should_reapply = bool(reapply)
                    else:
                        should_reapply = True
                    return
                await asyncio.sleep(0.2 if self.s.fake else 1.0)
            self.state.update(phase="failed", result={"status": "failed", "detail": "no answer from the helper"})
            cur_r = self.last_result()
            should_reapply = not (cur_r and cur_r.get("id") == rid and cur_r.get("status") == "updated")
        except asyncio.CancelledError:
            should_reapply = False
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("update failed")
            self.state.update(phase="failed", error=str(e))
            cur_r = self.last_result()
            should_reapply = not (cur_r and cur_r.get("id") == rid and cur_r.get("status") == "updated")
        finally:
            if stopped_workloads and should_reapply and self.core.controller.last_plan:
                try:
                    await self.core.controller.apply(self.core.controller.last_plan, "updater")
                except Exception as e:  # noqa: BLE001
                    self.state["reapply_error"] = str(e)


async def fake_helper_loop(ctl_dir: Path, updater: Updater) -> None:
    """In-process fake host helper: answers requests like the real one, without an engine. A version containing
    'bad' simulates a failed health check -> rolled_back."""
    req, res = ctl_dir / "update-request", ctl_dir / "update-result"
    last_hb = time.time()
    atomic_write(ctl_dir / "helper.json", {"engine": "fake", "version": "fake-1", "mode": "fake", "heartbeat": last_hb})
    while True:
        await asyncio.sleep(0.2)
        now = time.time()
        if now - last_hb >= 10.0:
            last_hb = now
            atomic_write(ctl_dir / "helper.json", {"engine": "fake", "version": "fake-1", "mode": "fake", "heartbeat": last_hb})
        if not req.is_file():
            continue
        try:
            r = json.loads(req.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        req.unlink(missing_ok=True)
        if not Path(r.get("backup", "")).is_dir():
            out = {"id": r["id"], "status": "refused", "detail": "backup missing", "version": r.get("version")}
        elif "bad" in str(r.get("version")):
            out = {"id": r["id"], "status": "rolled_back", "version": updater.version,
                   "detail": f"fake: {r['version']} did not become healthy; previous image and DB backup restored",
                   "log_tail": ["fake helper: health check failed 4 times"]}
        else:
            updater.version = r["version"]  # fake: the "new container" reports the new version
            out = {"id": r["id"], "status": "updated", "version": r["version"],
                   "detail": f"fake: now on {r['version']} ({r.get('digest')})", "log_tail": []}
        out["finished"] = time.time()
        atomic_write(res, out)
        atomic_write(ctl_dir / "helper.json", {"engine": "fake", "version": "fake-1", "mode": "fake", "heartbeat": time.time()})
