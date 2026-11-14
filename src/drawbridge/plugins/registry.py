"""Plugin discovery and the model-name registry (plan sections 2 and 3).

Sources:
- installed plugins: ``/data/plugins/<id>/<version>/`` with the active version recorded in the DB (``plugin_active``)
  and mirrored in ``/data/plugins/<id>/active`` (a text file; DECISIONS.md D-07: no symlinks, they fail on Windows);
- local development folders (``/plugins/dev`` by default): every sub-folder with a ``drawbridge.yaml`` is a plugin
  marked "unsigned, local" (plan section 3b, local development).

The core never knows a model name: names come from manifests.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..db import DB
from .manifest import Manifest, ManifestError, load_manifest

log = logging.getLogger("drawbridge.plugins")
MANIFEST = "drawbridge.yaml"


@dataclass
class Plugin:
    manifest: Manifest
    path: Path
    source: str                 # "installed" | "local"
    trust: str                  # official | community | experimental | local
    commit: str | None = None

    @property
    def id(self) -> str:
        return self.manifest.id

    def summary(self) -> dict:
        m = self.manifest
        return {
            "id": m.id, "version": m.version, "display_name": m.display_name, "summary": m.summary,
            "modality": m.modality, "api": m.api, "model_names": m.model_names, "source": self.source,
            "trust": self.trust, "commit": self.commit, "path": str(self.path), "fake": m.fake,
            "licence": m.licence.model_dump(), "facts": m.facts,
            "topologies": [t.model_dump() for t in m.topologies],
            "models": [w.model_dump() for w in m.models], "requires": m.requires.model_dump(),
            "build": m.build.model_dump(), "permissions": m.permissions.model_dump(),
            "sampling": m.sampling.model_dump(), "tool_parser": m.tool_parser, "vision": m.vision,
        }


@dataclass
class Registry:
    db: DB
    plugins_dir: Path
    dev_dirs: list[Path]
    plugins: dict[str, Plugin] = field(default_factory=dict)
    errors: list[dict] = field(default_factory=list)

    def scan(self) -> None:
        found: dict[str, Plugin] = {}
        errors: list[dict] = []
        # installed
        for row in self.db.all("SELECT a.id, a.version, i.trust, i.commit_sha FROM plugin_active a "
                               "LEFT JOIN plugin_installs i ON i.id=a.id AND i.version=a.version"):
            p = self.plugins_dir / row["id"] / row["version"]
            try:
                m = load_manifest(p / MANIFEST)
                found[m.id] = Plugin(m, p, "installed", row["trust"] or "community", row["commit_sha"])
            except ManifestError as e:
                errors.append({"path": str(p), "error": str(e)})
        # local dev folders (a dev folder wins over an installed copy of the same id, and says so)
        for d in self.dev_dirs:
            if not d.is_dir():
                continue
            candidates = [d] if (d / MANIFEST).is_file() else sorted(x for x in d.iterdir() if x.is_dir())
            for p in candidates:
                if not (p / MANIFEST).is_file():
                    continue
                try:
                    m = load_manifest(p / MANIFEST)
                except ManifestError as e:
                    errors.append({"path": str(p), "error": str(e)})
                    continue
                if m.id in found:
                    errors.append({"path": str(p), "error": f"local folder overrides installed plugin '{m.id}'"})
                found[m.id] = Plugin(m, p, "local", "local")
        # duplicate model names across plugins: first one wins, the rest is an error
        owner: dict[str, str] = {}
        for pid, pl in list(found.items()):
            for n in pl.manifest.model_names:
                if n in owner and owner[n] != pid:
                    errors.append({"path": str(pl.path), "error": f"model name '{n}' already used by '{owner[n]}'"})
                else:
                    owner[n] = pid
                    self._register_name(n, pid)
        self.plugins = found
        self.errors = errors
        for e in errors:
            log.warning("plugin: %s", e)

    def _register_name(self, name: str, plugin_id: str) -> None:
        """First sighting fixes the model's `created` time (stable across restarts, plan section 5c)."""
        if not self.db.one("SELECT 1 FROM model_registry WHERE name=?", (name,)):
            self.db.execute("INSERT INTO model_registry(name,plugin_id,created) VALUES(?,?,?)",
                            (name, plugin_id, time.time()))

    def created(self, name: str) -> float:
        r = self.db.one("SELECT created FROM model_registry WHERE name=?", (name,))
        return r["created"] if r else time.time()

    def get(self, pid: str) -> Plugin | None:
        return self.plugins.get(pid)

    def by_model(self, name: str) -> Plugin | None:
        for p in self.plugins.values():
            if name in p.manifest.model_names:
                return p
        return None
