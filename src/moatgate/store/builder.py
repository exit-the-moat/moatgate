"""Plugin build runner for build.kind in ('runtime', 'compile')."""

from __future__ import annotations

import asyncio
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from ..env_util import clean_subprocess_env
from ..errors import APIError

if TYPE_CHECKING:
    from ..core import Core
    from ..plugins.manifest import Manifest


class PluginBuilder:
    """Runs plugin setup/build.sh in isolated runtime directories with logged output."""

    def __init__(self, core: Core):
        self.core = core

    def list_builds(self, plugin_id: str | None = None, limit: int = 40) -> list[dict]:
        if plugin_id:
            return [dict(r) for r in self.core.db.all(
                "SELECT id,plugin_id,version,kind,status,log_path,started,finished,error "
                "FROM builds WHERE plugin_id=? ORDER BY started DESC LIMIT ?",
                (plugin_id, limit),
            )]
        return [dict(r) for r in self.core.db.all(
            "SELECT id,plugin_id,version,kind,status,log_path,started,finished,error "
            "FROM builds ORDER BY started DESC LIMIT ?",
            (limit,),
        )]

    def get_build(self, build_id: str) -> dict:
        row = self.core.db.one(
            "SELECT id,plugin_id,version,kind,status,log_path,started,finished,error FROM builds WHERE id=?",
            (build_id,),
        )
        if not row:
            raise APIError(404, "not_found_error", f"build '{build_id}' not found")
        lp = Path(row["log_path"])
        tail = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-120:] if lp.is_file() else []
        return {**dict(row), "log_tail": tail}

    async def build(self, pid: str, ver: str, manifest: Manifest, plugin_dir: Path,
                    principal: str = "system") -> dict:
        """Execute ``build.script`` for ``runtime`` or ``compile`` plugins with timeouts & logging."""
        kind = manifest.build.kind
        bid = uuid.uuid4().hex[:12]
        started = time.time()
        log_dir = self.core.settings.logs_dir / "builds"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{pid}-{ver}-{bid}.log"

        self.core.db.execute(
            "INSERT INTO builds(id,plugin_id,version,kind,status,log_path,started) VALUES(?,?,?,?,?,?,?)",
            (bid, pid, ver, kind, "running", str(log_path), started),
        )

        runtime_dir = self.core.settings.runtimes_dir / pid / ver
        runtime_dir.mkdir(parents=True, exist_ok=True)

        if kind == "none":
            log_path.write_text("build.kind=none; nothing to build\n", encoding="utf-8")
            self.core.db.execute(
                "UPDATE builds SET status='succeeded', finished=? WHERE id=?",
                (time.time(), bid),
            )
            return {"id": bid, "ok": True, "status": "succeeded", "runtime_dir": str(runtime_dir),
                    "log_path": str(log_path)}

        script_candidates = [
            ("build/build.sh", plugin_dir / "build" / "build.sh"),
            ("setup/build.sh", plugin_dir / "setup" / "build.sh"),
            ("build.sh", plugin_dir / "build.sh"),
        ]
        found = next(((rel, p.resolve()) for rel, p in script_candidates if p.is_file()), None)
        if not found:
            err = "build script missing (checked build/build.sh, setup/build.sh, build.sh)"
            log_path.write_text(err + "\n", encoding="utf-8")
            self.core.db.execute(
                "UPDATE builds SET status='failed', finished=?, error=? WHERE id=?",
                (time.time(), err, bid),
            )
            return {"id": bid, "ok": False, "status": "failed", "error": err, "log_path": str(log_path)}
        script_rel, script_path = found

        # In fake dev mode (no real compile toolchain), record a clean simulated build unless force-run.
        if self.core.settings.fake:
            log_path.write_text(
                f"[fake] skipped executing {script_rel} ({kind}) into {runtime_dir}\n",
                encoding="utf-8",
            )
            self.core.db.execute(
                "UPDATE builds SET status='succeeded', finished=? WHERE id=?",
                (time.time(), bid),
            )
            return {"id": bid, "ok": True, "status": "succeeded", "runtime_dir": str(runtime_dir),
                    "log_path": str(log_path)}

        timeout_min = int(os.environ.get("MOATGATE_BUILD_TIMEOUT_MIN", "45"))
        timeout_s = max(60, timeout_min * 60)
        bash = shutil.which("bash") or ("/bin/bash" if Path("/bin/bash").exists() else None)
        if not bash:
            err = "bash interpreter not found for build script"
            log_path.write_text(err + "\n", encoding="utf-8")
            self.core.db.execute(
                "UPDATE builds SET status='failed', finished=?, error=? WHERE id=?",
                (time.time(), err, bid),
            )
            return {"id": bid, "ok": False, "status": "failed", "error": err, "log_path": str(log_path)}

        env = clean_subprocess_env({
            "MOATGATE_PLUGIN_DIR": str(plugin_dir),
            "MOATGATE_RUNTIME_DIR": str(runtime_dir),
            "MOATGATE_CACHE_DIR": str(self.core.settings.cache_dir / pid),
            "MOATGATE_MODELS_DIR": str(self.core.settings.models_dir),
            "MOATGATE_PLUGIN_ID": pid,
            "MOATGATE_PLUGIN_VERSION": ver,
        }, strict=True)

        try:
            with open(log_path, "wb") as lf:
                proc = await asyncio.create_subprocess_exec(
                    bash, str(script_path),
                    cwd=str(plugin_dir),
                    env=env,
                    stdout=lf,
                    stderr=lf,
                )
                try:
                    rc = await asyncio.wait_for(proc.wait(), timeout=timeout_s)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    err = f"build timed out after {timeout_min} minutes"
                    self.core.db.execute(
                        "UPDATE builds SET status='failed', finished=?, error=? WHERE id=?",
                        (time.time(), err, bid),
                    )
                    return {"id": bid, "ok": False, "status": "failed", "error": err, "log_path": str(log_path)}
            if rc != 0:
                err = f"build script exited with status {rc}"
                self.core.db.execute(
                    "UPDATE builds SET status='failed', finished=?, error=? WHERE id=?",
                    (time.time(), err, bid),
                )
                self.core.db.event("plugin.build.failed", {"id": pid, "version": ver, "rc": rc}, principal)
                return {"id": bid, "ok": False, "status": "failed", "error": err, "log_path": str(log_path)}
            self.core.db.execute("UPDATE builds SET status='succeeded', finished=? WHERE id=?", (time.time(), bid))
            self.core.db.event("plugin.build.succeeded", {"id": pid, "version": ver, "kind": kind}, principal)
            return {"id": bid, "ok": True, "status": "succeeded", "runtime_dir": str(runtime_dir),
                    "log_path": str(log_path)}
        except Exception as ex:  # noqa: BLE001
            err = f"{type(ex).__name__}: {ex}"
            self.core.db.execute(
                "UPDATE builds SET status='failed', finished=?, error=? WHERE id=?",
                (time.time(), err, bid),
            )
            return {"id": bid, "ok": False, "status": "failed", "error": err, "log_path": str(log_path)}
