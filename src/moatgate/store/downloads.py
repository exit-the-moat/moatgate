"""Download manager with the licence gate (plan section 2, "Download manager").

- Only models that an installed plugin declares can be downloaded (the core knows no model names).
- The licence is shown first; the download starts only with a recorded acceptance (who, when, repo, revision, licence).
- Fake mode: a timed fake download that writes a marker folder under ``/data/models/hf/<org>/<repo>@<revision>/``.
- Real mode: ``huggingface_hub.snapshot_download`` with the pinned revision and ``allow_patterns`` (resumable),
  progress from the bytes on disk, then a sha256 check of every LFS file against HF's published hashes.
  TODO(server): drop the page cache for the new files before hashing (plan section 2) on Linux.
- The HF token for gated repos is write-only: stored in ``/data/secrets/hf_token`` (0600), never logged or returned.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import logging
import os
import shutil
import time
from pathlib import Path

from ..config import Settings
from ..db import DB
from ..errors import APIError
from ..plugins.registry import Registry

log = logging.getLogger("moatgate.downloads")


def dl_key(repo: str, revision: str) -> str:
    return f"{repo}@{revision}"


class Downloads:
    def __init__(self, settings: Settings, db: DB, registry: Registry):
        self.s = settings
        self.db = db
        self.reg = registry
        self._tasks: dict[str, asyncio.Task] = {}

    # ---- secrets ----
    @property
    def token_path(self) -> Path:
        return self.s.secrets_dir / "hf_token"

    def set_token(self, token: str | None) -> None:
        if not token:
            self.token_path.unlink(missing_ok=True)
            return
        fd = os.open(self.token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token.strip())
        self.db.event("secrets.hf_token_set", {})

    def token_set(self) -> bool:
        return self.token_path.is_file() and self.token_path.stat().st_size > 0

    # ---- state ----
    def declared(self) -> list[dict]:
        """Every model an installed plugin declares, with plugin ids and download state."""
        out: dict[str, dict] = {}
        for p in self.reg.plugins.values():
            for w in p.manifest.models:
                k = dl_key(w.repo, w.revision)
                e = out.setdefault(k, {**w.model_dump(), "key": k, "plugins": [], "modality": p.manifest.modality,
                                       "plugin_licence": p.manifest.licence.model_dump()})
                e["plugins"].append(p.id)
        for k, e in out.items():
            e.update(self.state(e["repo"], e["revision"]))
        return sorted(out.values(), key=lambda e: e["repo"].lower())

    def find_declared(self, repo: str, revision: str) -> dict | None:
        return next((e for e in self.declared() if e["repo"] == repo and e["revision"] == revision), None)

    def state(self, repo: str, revision: str) -> dict:
        r = self.db.one("SELECT * FROM downloads WHERE key=?", (dl_key(repo, revision),))
        acc = self.db.one("SELECT principal, ts, licence FROM licence_acceptances WHERE repo=? AND revision=? "
                          "ORDER BY ts DESC LIMIT 1", (repo, revision))
        return {
            "state": r["state"] if r else "not_downloaded",
            "progress": r["progress"] if r else 0.0,
            "error": r["error"] if r else None,
            "licence_accepted": {"by": acc["principal"], "ts": acc["ts"], "licence": acc["licence"]} if acc else None,
            "path": str(self.path(repo, revision)),
        }

    def path(self, repo: str, revision: str) -> Path:
        return self.s.models_dir / f"{repo}@{revision}"

    def _set(self, repo: str, revision: str, state: str, progress: float, error: str | None = None) -> None:
        self.db.execute("INSERT INTO downloads(key,repo,revision,state,progress,error,updated) VALUES(?,?,?,?,?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET state=excluded.state, progress=excluded.progress, "
                        "error=excluded.error, updated=excluded.updated",
                        (dl_key(repo, revision), repo, revision, state, progress, error, time.time()))

    def weights_ready(self, plugin_id: str, topology: str | None = None) -> tuple[bool, str]:
        p = self.reg.get(plugin_id)
        if not p:
            return False, "plugin not installed"
        missing = []
        t = p.manifest.topology(topology) if topology else None
        for w in p.manifest.weights_of(t):
            st = self.state(w.repo, w.revision)
            if st["state"] != "downloaded":
                missing.append(f"{w.repo} ({st['state'].replace('_', ' ')})")
            elif not st["licence_accepted"]:
                missing.append(f"{w.repo} (licence not accepted)")
        return (not missing), ("weights missing: " + ", ".join(missing)) if missing else ""

    # ---- actions ----
    async def start(self, repo: str, revision: str, accept_licence: bool, principal: str) -> dict:
        e = self.find_declared(repo, revision)
        if not e:
            raise APIError(404, "not_found_error", f"{repo}@{revision} is not declared by any installed plugin; "
                                                   "install a plugin that supports it first")
        if e["state"] in ("downloading", "verifying", "downloaded"):
            return e
        if not accept_licence:
            raise APIError(400, "invalid_request_error", f"accept the licence of {repo} ({e['licence']}) first",
                           extra={"licence": e["licence"]})
        if e.get("gated") and not self.token_set():
            raise APIError(400, "invalid_request_error", f"{repo} is gated: set a Hugging Face token first")
        self.db.execute("INSERT INTO licence_acceptances(repo,revision,licence,principal,ts) VALUES(?,?,?,?,?)",
                        (repo, revision, e["licence"], principal, time.time()))
        self.db.event("download.start", {"repo": repo, "revision": revision, "licence": e["licence"]}, principal)
        self._set(repo, revision, "downloading", 0.0)
        k = dl_key(repo, revision)
        self._tasks[k] = asyncio.create_task(self._run(repo, revision, e))
        return self.find_declared(repo, revision)

    async def _run(self, repo: str, revision: str, e: dict) -> None:
        try:
            if self.s.fake:
                await self._fake(repo, revision, e)
            else:
                await self._real(repo, revision, e)
            self._set(repo, revision, "downloaded", 1.0)
            self.db.event("download.done", {"repo": repo, "revision": revision})
        except asyncio.CancelledError:
            self._set(repo, revision, "not_downloaded", 0.0, "cancelled")
            raise
        except Exception as ex:  # noqa: BLE001
            log.exception("download %s failed", repo)
            self._set(repo, revision, "failed", 0.0, f"{type(ex).__name__}: {ex}")
            self.db.event("download.failed", {"repo": repo, "revision": revision, "error": str(ex)})

    async def _fake(self, repo: str, revision: str, e: dict) -> None:
        steps = 20
        for i in range(1, steps + 1):
            await asyncio.sleep(0.15 * self.s.fake_speed)
            self._set(repo, revision, "downloading", i / steps)
        p = self.path(repo, revision)
        p.mkdir(parents=True, exist_ok=True)
        (p / "FAKE_DOWNLOAD.txt").write_text(f"fake download of {repo}@{revision} (Moatgate fake mode)\n")
        (p / "LICENCE.txt").write_text(f"Licence record for {repo}@{revision}: {e.get('licence', 'unknown')}\n")
        self._archive_licences(repo, revision, p)

    def _archive_licences(self, repo: str, revision: str, target: Path) -> None:
        """Archive LICENCE/LICENSE/NOTICE/COPYING files into licences_dir after download."""
        dest = self.s.licences_dir / f"{repo.replace('/', '__')}@{revision}"
        dest.mkdir(parents=True, exist_ok=True)
        for p in target.rglob("*"):
            if not p.is_file() or ".cache" in p.parts:
                continue
            low = p.name.lower()
            if low.startswith(("licence", "license", "notice", "copying")):
                try:
                    shutil.copy2(p, dest / p.name)
                except OSError:
                    pass

    async def _real(self, repo: str, revision: str, e: dict) -> None:
        """huggingface_hub snapshot at the pinned revision (resumable), progress from the bytes on disk, then a
        sha256 check of every LFS file against the hashes HF publishes (plan section 2)."""
        try:
            from huggingface_hub import HfApi, snapshot_download  # type: ignore
        except ImportError as ex:
            raise RuntimeError("huggingface_hub is not installed in this image") from ex
        token = self.token_path.read_text().strip() if self.token_set() else None
        patterns = e.get("allow_patterns")
        info = await asyncio.to_thread(HfApi().model_info, repo, revision=revision, files_metadata=True, token=token)
        files = [f for f in info.siblings if not patterns or any(fnmatch.fnmatch(f.rfilename, pt) for pt in patterns)]
        total = sum(f.size or 0 for f in files) or 1
        self.db.execute("UPDATE downloads SET bytes_total=? WHERE key=?", (total, dl_key(repo, revision)))
        target = self.path(repo, revision)
        target.mkdir(parents=True, exist_ok=True)
        job = asyncio.create_task(asyncio.to_thread(
            snapshot_download, repo_id=repo, revision=info.sha or revision, local_dir=str(target),
            allow_patterns=patterns, token=token))
        while not job.done():
            await asyncio.sleep(1.0)
            have = sum(f.stat().st_size for f in target.rglob("*") if f.is_file() and ".cache" not in f.parts)
            self._set(repo, revision, "downloading", min(0.99, have / total))
        await job
        self._archive_licences(repo, revision, target)
        self._set(repo, revision, "verifying", 0.99)
        bad = await asyncio.to_thread(self._verify, target, files)
        if bad:
            raise RuntimeError(f"sha256 mismatch after download: {', '.join(bad[:5])}")

    @staticmethod
    def _verify(target: Path, files) -> list[str]:
        bad = []
        for f in files:
            lfs = getattr(f, "lfs", None)
            want = (lfs.sha256 if hasattr(lfs, "sha256") else (lfs or {}).get("sha256")) if lfs else None
            if not want:
                continue
            h = hashlib.sha256()
            fp = target / f.rfilename
            with open(fp, "rb") as fh:
                if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                    try:
                        os.posix_fadvise(fh.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                    except OSError:
                        pass
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != want:
                bad.append(f.rfilename)
        return bad

    def cancel(self, repo: str, revision: str) -> bool:
        t = self._tasks.pop(dl_key(repo, revision), None)
        if t and not t.done():
            t.cancel()
            return True
        return False

    def delete(self, repo: str, revision: str, in_use: bool) -> None:
        if in_use:
            raise APIError(409, "invalid_request_error", f"{repo} is used by a running instance; stop it first")
        self.cancel(repo, revision)
        p = self.path(repo, revision)
        if p.exists():
            shutil.rmtree(p)
        self.db.execute("DELETE FROM downloads WHERE key=?", (dl_key(repo, revision),))
        self.db.event("download.delete", {"repo": repo, "revision": revision})

    async def shutdown(self) -> None:
        for t in self._tasks.values():
            t.cancel()
