"""Storage inspector & safe pruner for weights, caches, runtimes, plugins, logs, and outputs."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING

from ..errors import APIError

if TYPE_CHECKING:
    from ..core import Core


def _dir_size_bytes(path: Path) -> tuple[int, int]:
    """Return (total_bytes, file_count) under ``path`` without following symlinks."""
    if not path.exists():
        return 0, 0
    total = 0
    count = 0
    for root, _, files in os.walk(path, followlinks=False):
        for fn in files:
            p = Path(root) / fn
            try:
                st = p.lstat()
                total += st.st_size
                count += 1
            except OSError:
                pass
    return total, count


class StorageManager:
    """Computes Moatgate disk usage and safely deletes/prunes non-active data."""

    def __init__(self, core: Core):
        self.core = core

    def _active_refs(self) -> tuple[set[str], set[str], set[str]]:
        """Return (active_model_ids, active_plugin_ids, active_output_paths)."""
        ctl = self.core.controller
        active_plugins: set[str] = set()
        if ctl.current_plan:
            for a in ctl.current_plan.assignments:
                active_plugins.add(a.plugin)
        for inst in ctl.actual.values():
            active_plugins.add(inst.plugin.id)
        active_models: set[str] = set()
        for pid in active_plugins:
            p = self.core.registry.get(pid)
            if p:
                for w in p.manifest.models:
                    active_models.add(f"{w.repo}@{w.revision}")
        return active_models, active_plugins, set()

    def summary(self) -> dict:
        s = self.core.settings
        active_models, active_plugins, _ = self._active_refs()
        du = shutil.disk_usage(s.data_dir)

        categories = []
        for name, path in (
            ("models", s.models_dir),
            ("cache", s.cache_dir),
            ("outputs", s.outputs_dir),
            ("plugins", s.plugins_dir),
            ("runtimes", s.runtimes_dir),
            ("logs", s.logs_dir),
            ("voices", s.voices_dir),
            ("backups", s.backups_dir),
        ):
            b, cnt = _dir_size_bytes(path)
            categories.append({
                "name": name,
                "path": str(path),
                "bytes": b,
                "gb": round(b / 1024 ** 3, 3),
                "files": cnt,
            })

        weights = []
        if s.models_dir.is_dir():
            weight_dirs: list[Path] = []
            for d1 in sorted(s.models_dir.iterdir()):
                if not d1.is_dir():
                    continue
                if "@" in d1.name:
                    weight_dirs.append(d1)
                else:
                    for d2 in sorted(d1.iterdir()):
                        if d2.is_dir() and "@" in d2.name:
                            weight_dirs.append(d2)
            for d in weight_dirs:
                b, cnt = _dir_size_bytes(d)
                wid = d.relative_to(s.models_dir).as_posix()
                weights.append({
                    "id": wid,
                    "path": str(d),
                    "bytes": b,
                    "gb": round(b / 1024 ** 3, 3),
                    "files": cnt,
                    "in_use": wid in active_models,
                    "partial": (d / ".partial").exists(),
                })

        caches = []
        if s.cache_dir.is_dir():
            for d in sorted(s.cache_dir.iterdir()):
                if not d.is_dir():
                    continue
                b, cnt = _dir_size_bytes(d)
                caches.append({
                    "name": d.name,
                    "path": str(d),
                    "bytes": b,
                    "gb": round(b / 1024 ** 3, 3),
                    "files": cnt,
                })

        runtimes = []
        if s.runtimes_dir.is_dir():
            for d in sorted(s.runtimes_dir.iterdir()):
                if not d.is_dir():
                    continue
                b, cnt = _dir_size_bytes(d)
                runtimes.append({
                    "id": d.name,
                    "path": str(d),
                    "bytes": b,
                    "gb": round(b / 1024 ** 3, 3),
                    "files": cnt,
                    "in_use": d.name in active_plugins,
                })

        return {
            "disk": {
                "path": str(s.data_dir),
                "total_gb": round(du.total / 1024 ** 3, 2),
                "used_gb": round(du.used / 1024 ** 3, 2),
                "free_gb": round(du.free / 1024 ** 3, 2),
            },
            "categories": categories,
            "weights": weights,
            "caches": caches,
            "runtimes": runtimes,
        }

    def delete_weight(self, model_id: str, principal: str) -> dict:
        if "\\" in model_id or ".." in model_id or model_id.startswith("/"):
            raise APIError(400, "invalid_request_error", "invalid model id")
        root = self.core.settings.models_dir.resolve()
        target = (self.core.settings.models_dir / model_id).resolve()
        if target == root or not target.is_relative_to(root):
            raise APIError(400, "invalid_request_error", "invalid model id")
        active_models, _, _ = self._active_refs()
        for am in active_models:
            active_path = (self.core.settings.models_dir / am).resolve()
            if target == active_path or target.is_relative_to(active_path) or active_path.is_relative_to(target):
                raise APIError(409, "invalid_request_error", f"weights '{model_id}' are used by the active plan")
        if not target.exists():
            raise APIError(404, "not_found_error", f"weights '{model_id}' not found")
        # Refuse deleting weights that are actively downloading or quantizing.
        for dk, task in list(self.core.downloads._tasks.items()):
            if task.done():
                continue
            dl_path = (self.core.settings.models_dir / dk).resolve()
            if dl_path == target or dl_path.is_relative_to(target) or target.is_relative_to(dl_path):
                raise APIError(409, "invalid_request_error",
                               f"weights '{model_id}' are currently downloading or quantizing; cancel first")
        freed, _ = _dir_size_bytes(target)
        shutil.rmtree(target)
        self.core.db.execute(
            "DELETE FROM downloads WHERE key=? OR key LIKE ?",
            (model_id, f"{model_id}/%"),
        )
        self.core.db.event("storage.delete_weight", {"model": model_id, "freed_bytes": freed}, principal)
        return {"deleted": model_id, "freed_bytes": freed}

    def delete_cache(self, cache_name: str, principal: str) -> dict:
        if not cache_name or "/" in cache_name or "\\" in cache_name or ".." in cache_name:
            raise APIError(400, "invalid_request_error", "invalid cache name")
        _, active_plugins, _ = self._active_refs()
        if cache_name in active_plugins:
            raise APIError(409, "invalid_request_error", f"cache '{cache_name}' belongs to an active plugin")
        root = self.core.settings.cache_dir.resolve()
        target = (self.core.settings.cache_dir / cache_name).resolve()
        if target == root or not target.is_relative_to(root):
            raise APIError(400, "invalid_request_error", "invalid cache name")
        if not target.exists():
            raise APIError(404, "not_found_error", f"cache '{cache_name}' not found")
        freed, _ = _dir_size_bytes(target)
        shutil.rmtree(target)
        self.core.db.event("storage.delete_cache", {"cache": cache_name, "freed_bytes": freed}, principal)
        return {"deleted": cache_name, "freed_bytes": freed}

    def prune_outputs(self, older_than_days: float, principal: str) -> dict:
        cutoff = time.time() - max(0.0, float(older_than_days)) * 86400.0
        rows = self.core.db.all(
            "SELECT id, path, poster_path, size_bytes FROM outputs WHERE pinned=0 AND created < ?",
            (cutoff,),
        )
        freed = 0
        deleted = 0
        for row in rows:
            for p_str in (row["path"], row["poster_path"]):
                if not p_str:
                    continue
                p = Path(p_str)
                for fp in (p, p.with_name(p.name + ".meta.json")):
                    if fp.is_file():
                        try:
                            freed += fp.stat().st_size
                            fp.unlink()
                        except OSError:
                            pass
            self.core.db.execute("DELETE FROM outputs WHERE id=?", (row["id"],))
            deleted += 1
        self.core.db.event("storage.prune_outputs", {"deleted": deleted, "freed_bytes": freed}, principal)
        return {"deleted": deleted, "freed_bytes": freed}
