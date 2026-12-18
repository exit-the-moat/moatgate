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
import inspect
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from ..config import Settings
from ..db import DB
from ..env_util import clean_subprocess_env
from ..errors import APIError
from ..plugins.registry import Registry

log = logging.getLogger("moatgate.downloads")


def dl_key(repo: str, revision: str) -> str:
    return f"{repo}@{revision}"


def _terminate_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


class Downloads:
    def __init__(self, settings: Settings, db: DB, registry: Registry):
        self.s = settings
        self.db = db
        self.reg = registry
        self._tasks: dict[str, asyncio.Task] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._bg_events: dict[str, threading.Event] = {}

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
    def _has_weights_on_disk(self, repo: str, revision: str) -> bool:
        """Fast O(1)-ish check whether a pre-existing non-empty weight snapshot exists (or is symlinked) on disk."""
        p = self.path(repo, revision)
        try:
            if not p.is_dir() or (p / ".partial").exists():
                return False
            with os.scandir(p) as it:
                for entry in it:
                    name = entry.name
                    if name == ".cache" or name.startswith("."):
                        continue
                    if entry.is_file(follow_symlinks=True):
                        return True
                    if entry.is_dir(follow_symlinks=True):
                        try:
                            with os.scandir(entry.path) as sub:
                                if any(not s.name.startswith(".") for s in sub):
                                    return True
                        except OSError:
                            continue
        except OSError:
            return False
        return False

    def _quantize_info(self, repo: str, revision: str) -> tuple[str, dict] | None:
        """Return (plugin_id, quantize_dict) if any installed plugin declares a quantize step for repo@revision."""
        for p in self.reg.plugins.values():
            for w in p.manifest.models:
                if w.repo == repo and w.revision == revision and w.quantize:
                    q = w.quantize.model_dump()
                    subdir = q.get("cache_subdir") or (w.local_name or repo.split("/")[-1])
                    q["_out_dir"] = self.s.cache_dir / p.id / subdir
                    return p.id, q
        return None

    def _is_quantized_on_disk(self, repo: str, revision: str) -> bool:
        """True if repo@revision needs no local quantize step, or its quantized output marker is complete."""
        info = self._quantize_info(repo, revision)
        if not info:
            return True
        _pid, q = info
        out_dir: Path = q["_out_dir"]
        if self.s.fake:
            return (out_dir / "QUANTIZED.txt").is_file()
        if (out_dir / ".partial").exists():
            return False
        if (out_dir / ".quantized_ok").is_file():
            return True
        try:
            if not out_dir.is_dir():
                return False
            with os.scandir(out_dir) as it:
                return any(not e.name.startswith(".") for e in it)
        except OSError:
            return False

    def reconcile(self) -> int:
        """Discover pre-existing non-empty model snapshots under models_dir without forcing re-download.

        Licence acceptance is tracked separately (in ``licence_acceptances``) so operators must still
        confirm/accept the licence before loading, without re-downloading hundreds of GB.
        """
        found = 0
        seen: set[str] = set()
        for p in self.reg.plugins.values():
            for w in p.manifest.models:
                k = dl_key(w.repo, w.revision)
                if k in seen:
                    continue
                seen.add(k)
                if k in self._tasks and not self._tasks[k].done():
                    continue
                r = self.db.one("SELECT state, error FROM downloads WHERE key=?", (k,))
                if r and (r["state"] in ("downloading", "verifying", "quantizing", "downloaded", "failed") or r["error"]):
                    continue
                if self._has_weights_on_disk(w.repo, w.revision) and self._is_quantized_on_disk(w.repo, w.revision):
                    self._set(w.repo, w.revision, "downloaded", 1.0, None)
                    self._archive_licences(w.repo, w.revision, self.path(w.repo, w.revision))
                    self.db.event("download.reconciled", {"repo": w.repo, "revision": w.revision})
                    found += 1
        return found

    def declared(self) -> list[dict]:
        """Every model an installed plugin declares, with plugin ids and download state."""
        self.reconcile()
        out: dict[str, dict] = {}
        for p in self.reg.plugins.values():
            for w in p.manifest.models:
                k = dl_key(w.repo, w.revision)
                e = out.setdefault(k, {**w.model_dump(), "key": k, "plugins": [], "modality": p.manifest.modality,
                                       "plugin_licence": p.manifest.licence.model_dump(),
                                       "quantize_plugin": p.id if w.quantize else None})
                if w.quantize and not e.get("quantize"):
                    e["quantize"] = w.quantize.model_dump()
                    e["quantize_plugin"] = p.id
                e["plugins"].append(p.id)
        for k, e in out.items():
            e.update(self.state(e["repo"], e["revision"]))
        return sorted(out.values(), key=lambda e: e["repo"].lower())

    def find_declared(self, repo: str, revision: str) -> dict | None:
        return next((e for e in self.declared() if e["repo"] == repo and e["revision"] == revision), None)

    def state(self, repo: str, revision: str) -> dict:
        k = dl_key(repo, revision)
        r = self.db.one("SELECT * FROM downloads WHERE key=?", (k,))
        active = k in self._tasks and not self._tasks[k].done()
        has_disk = self._has_weights_on_disk(repo, revision)
        quant_ok = self._is_quantized_on_disk(repo, revision)
        if not active:
            if r and r["state"] == "downloaded" and not has_disk:
                self.db.execute("DELETE FROM downloads WHERE key=?", (k,))
                r = None
            elif (
                (not r or (r["state"] == "not_downloaded" and not r["error"]))
                and has_disk
                and quant_ok
            ):
                self._set(repo, revision, "downloaded", 1.0, None)
                r = self.db.one("SELECT * FROM downloads WHERE key=?", (k,))
        acc = self.db.one("SELECT principal, ts, licence FROM licence_acceptances WHERE repo=? AND revision=? "
                          "ORDER BY ts DESC LIMIT 1", (repo, revision))
        st_name = r["state"] if r else "not_downloaded"
        return {
            "state": st_name,
            "on_disk": has_disk,
            "quantized": quant_ok,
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
            elif w.quantize and not self._is_quantized_on_disk(w.repo, w.revision):
                missing.append(f"{w.repo} (quantize incomplete)")
            elif not st["licence_accepted"]:
                missing.append(f"{w.repo} (licence not accepted)")
        return (not missing), ("weights missing: " + ", ".join(missing)) if missing else ""

    # ---- actions ----
    async def start(self, repo: str, revision: str, accept_licence: bool, principal: str) -> dict:
        e = self.find_declared(repo, revision)
        if not e:
            raise APIError(404, "not_found_error", f"{repo}@{revision} is not declared by any installed plugin; "
                                                   "install a plugin that supports it first")
        if e["state"] in ("downloading", "verifying", "quantizing"):
            return e
        if e["state"] == "downloaded":
            if e.get("licence_accepted"):
                return e
            if not accept_licence:
                raise APIError(400, "invalid_request_error", f"accept the licence of {repo} ({e['licence']}) first",
                               extra={"licence": e["licence"]})
            self.db.execute("INSERT INTO licence_acceptances(repo,revision,licence,principal,ts) VALUES(?,?,?,?,?)",
                            (repo, revision, e["licence"], principal, time.time()))
            self.db.event("download.licence_accepted", {"repo": repo, "revision": revision, "licence": e["licence"],
                                                        "reconciled": True}, principal)
            return self.find_declared(repo, revision)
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
        self._cancel_events[k] = threading.Event()
        self._tasks[k] = asyncio.create_task(self._run(repo, revision, e))
        return self.find_declared(repo, revision)

    async def quantize(self, repo: str, revision: str, principal: str) -> dict:
        """Run or re-run a plugin's local quantization step on already-downloaded HF weights."""
        e = self.find_declared(repo, revision)
        if not e:
            raise APIError(404, "not_found_error", f"{repo}@{revision} is not declared by any installed plugin")
        if not e.get("quantize"):
            raise APIError(400, "invalid_request_error", f"{repo}@{revision} does not declare a local quantize step")
        if e["state"] in ("downloading", "verifying", "quantizing"):
            return e
        if not self._has_weights_on_disk(repo, revision):
            raise APIError(409, "invalid_request_error", f"download {repo}@{revision} from Hugging Face first")
        self.db.event("download.quantize.start", {"repo": repo, "revision": revision}, principal)
        self._set(repo, revision, "quantizing", 0.0)
        k = dl_key(repo, revision)
        self._cancel_events[k] = threading.Event()
        self._tasks[k] = asyncio.create_task(self._run_quantize_only(repo, revision, e))
        return self.find_declared(repo, revision)

    async def _run_quantize_only(self, repo: str, revision: str, e: dict) -> None:
        k = dl_key(repo, revision)
        cancel_ev = self._cancel_events.setdefault(k, threading.Event())
        try:
            await self._quantize(repo, revision, e, cancel_ev)
            self._set(repo, revision, "downloaded", 1.0)
            self.db.event("download.quantized", {"repo": repo, "revision": revision})
        except asyncio.CancelledError:
            cancel_ev.set()
            proc = self._procs.get(k)
            if proc:
                _terminate_proc(proc)
            self._set(repo, revision, "downloaded", 1.0, "quantize cancelled")
            raise
        except Exception as ex:  # noqa: BLE001
            if cancel_ev.is_set():
                self._set(repo, revision, "downloaded", 1.0, "quantize cancelled")
                return
            log.exception("quantize %s failed", repo)
            self._set(repo, revision, "failed", 0.0, f"quantize failed: {type(ex).__name__}: {ex}")
            self.db.event("download.quantize.failed", {"repo": repo, "revision": revision, "error": str(ex)})
        finally:
            self._tasks.pop(k, None)
            self._cancel_events.pop(k, None)

    async def _run(self, repo: str, revision: str, e: dict) -> None:
        k = dl_key(repo, revision)
        cancel_ev = self._cancel_events.setdefault(k, threading.Event())
        try:
            if self.s.fake:
                await self._fake(repo, revision, e)
            else:
                await self._real(repo, revision, e, cancel_ev)
            if e.get("quantize"):
                await self._quantize(repo, revision, e, cancel_ev)
                self.db.event("download.quantized", {"repo": repo, "revision": revision})
            self._set(repo, revision, "downloaded", 1.0)
            self.db.event("download.done", {"repo": repo, "revision": revision})
        except asyncio.CancelledError:
            cancel_ev.set()
            proc = self._procs.get(k)
            if proc:
                _terminate_proc(proc)
            self._set(repo, revision, "not_downloaded", 0.0, "cancelled")
            raise
        except Exception as ex:  # noqa: BLE001
            if cancel_ev.is_set():
                self._set(repo, revision, "not_downloaded", 0.0, "cancelled")
                return
            log.exception("download %s failed", repo)
            self._set(repo, revision, "failed", 0.0, f"{type(ex).__name__}: {ex}")
            self.db.event("download.failed", {"repo": repo, "revision": revision, "error": str(ex)})
        finally:
            self._tasks.pop(k, None)
            self._cancel_events.pop(k, None)

    async def _quantize(self, repo: str, revision: str, e: dict, cancel_ev: threading.Event | None = None) -> None:
        k = dl_key(repo, revision)
        q = e.get("quantize") or {}
        pid = e.get("quantize_plugin") or (e.get("plugins") or [None])[0]
        pl = self.reg.get(pid) if pid else None
        if not pl:
            raise RuntimeError(f"quantize plugin '{pid}' not found")
        subdir = q.get("cache_subdir") or (e.get("local_name") or repo.split("/")[-1])
        out_dir = self.s.cache_dir / pl.id / subdir
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / ".quantized_ok").unlink(missing_ok=True)
        self._set(repo, revision, "quantizing", 0.0)
        if self.s.fake:
            (out_dir / "QUANTIZED.txt").unlink(missing_ok=True)
            steps = 10
            for i in range(1, steps + 1):
                await asyncio.sleep(0.08 * self.s.fake_speed)
                self._set(repo, revision, "quantizing", i / steps)
            (out_dir / "QUANTIZED.txt").write_text(
                f"fake local quantize ({q.get('format', 'bf4')}) for {repo}@{revision}\n", encoding="utf-8")
            return
        partial_marker = out_dir / ".partial"
        partial_marker.write_text("quantizing\n", encoding="utf-8")
        entry = list(q.get("entry") or [])
        if not entry:
            raise RuntimeError(f"quantize entry missing for {repo}")
        if entry[0] in ("python", "python3"):
            entry[0] = sys.executable
        env = clean_subprocess_env({
            "MOATGATE_RAW_WEIGHTS_DIR": str(self.path(repo, revision)),
            "MOATGATE_QUANT_OUT_DIR": str(out_dir),
            "MOATGATE_CACHE_DIR": str(self.s.cache_dir / pl.id),
            "MOATGATE_PLUGIN_DIR": str(pl.path),
            "MOATGATE_MODEL_REPO": repo,
            "MOATGATE_MODEL_REVISION": revision,
            "MOATGATE_QUANT_FORMAT": str(q.get("format", "bf4")),
            "PYTHONUNBUFFERED": "1",
        })
        prog_re = re.compile(r"MOATGATE_QUANT_PROGRESS\s+([0-9]*\.?[0-9]+)")
        bg_done = threading.Event()
        self._bg_events[k] = bg_done

        def _exec() -> tuple[int, list[str]]:
            tail: list[str] = []
            proc: subprocess.Popen | None = None
            try:
                if cancel_ev and cancel_ev.is_set():
                    return -1, ["cancelled"]
                popen_kwargs: dict = {
                    "cwd": str(pl.path),
                    "env": env,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "text": True,
                    "bufsize": 1,
                }
                if os.name != "nt":
                    popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen(entry, **popen_kwargs)
                self._procs[k] = proc
                if cancel_ev and cancel_ev.is_set():
                    _terminate_proc(proc)
                    return -1, ["cancelled"]
                assert proc.stdout is not None
                for line in proc.stdout:
                    if cancel_ev and cancel_ev.is_set():
                        _terminate_proc(proc)
                        break
                    s = line.rstrip()
                    tail.append(s)
                    if len(tail) > 40:
                        tail.pop(0)
                    m = prog_re.search(s)
                    if m:
                        try:
                            val = max(0.0, min(0.99, float(m.group(1))))
                            self._set(repo, revision, "quantizing", val)
                        except ValueError:
                            pass
                return proc.wait(), tail
            finally:
                if proc is not None:
                    if proc.poll() is None:
                        _terminate_proc(proc)
                    if proc.stdout is not None:
                        try:
                            proc.stdout.close()
                        except OSError:
                            pass
                self._procs.pop(k, None)
                bg_done.set()

        try:
            rc, tail = await asyncio.to_thread(_exec)
        finally:
            if cancel_ev and cancel_ev.is_set():
                proc = self._procs.get(k)
                if proc:
                    _terminate_proc(proc)
        if cancel_ev and cancel_ev.is_set():
            raise asyncio.CancelledError()
        if rc != 0:
            raise RuntimeError(f"local quantize exited {rc}: {' | '.join(tail[-5:])}")
        partial_marker.unlink(missing_ok=True)
        (out_dir / ".quantized_ok").write_text(f"{repo}@{revision}\n", encoding="utf-8")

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
        """Archive top-level LICENCE/LICENSE/NOTICE/COPYING files into licences_dir after download/reconcile."""
        dest = self.s.licences_dir / f"{repo.replace('/', '__')}@{revision}"
        try:
            with os.scandir(target) as it:
                entries = list(it)
        except OSError:
            return
        for entry in entries:
            if not entry.is_file(follow_symlinks=True):
                continue
            low = entry.name.lower()
            if low.startswith(("licence", "license", "notice", "copying")):
                try:
                    dest.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(entry.path, dest / entry.name)
                except OSError:
                    pass

    async def _real(self, repo: str, revision: str, e: dict, cancel_ev: threading.Event | None = None) -> None:
        """huggingface_hub snapshot at the pinned revision (resumable), progress from the bytes on disk, then a
        sha256 check of every LFS file against the hashes HF publishes (plan section 2)."""
        try:
            from huggingface_hub import HfApi, snapshot_download  # type: ignore
        except ImportError as ex:
            raise RuntimeError("huggingface_hub is not installed in this image") from ex
        k = dl_key(repo, revision)
        token = self.token_path.read_text().strip() if self.token_set() else None
        patterns = e.get("allow_patterns")
        info = await asyncio.to_thread(HfApi().model_info, repo, revision=revision, files_metadata=True, token=token)
        if cancel_ev and cancel_ev.is_set():
            raise asyncio.CancelledError()
        files = [f for f in info.siblings if not patterns or any(fnmatch.fnmatch(f.rfilename, pt) for pt in patterns)]
        total = sum(f.size or 0 for f in files) or 1
        self.db.execute("UPDATE downloads SET bytes_total=? WHERE key=?", (total, k))
        target = self.path(repo, revision)
        target.mkdir(parents=True, exist_ok=True)
        partial = target / ".partial"
        partial.write_text("in-progress\n", encoding="utf-8")

        dl_kwargs: dict = {
            "repo_id": repo,
            "revision": info.sha or revision,
            "local_dir": str(target),
            "allow_patterns": patterns,
            "token": token,
        }
        if cancel_ev is not None:
            try:
                sig = inspect.signature(snapshot_download)
                accepts_tqdm = "tqdm_class" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_tqdm = False
            if accepts_tqdm:
                try:
                    from tqdm.auto import tqdm as _BaseTqdm  # type: ignore

                    class _CancelTqdm(_BaseTqdm):
                        def update(self, n=1):
                            if cancel_ev.is_set():
                                raise RuntimeError("download cancelled")
                            return super().update(n)

                    dl_kwargs["tqdm_class"] = _CancelTqdm
                except ImportError:
                    pass

        bg_done = threading.Event()
        self._bg_events[k] = bg_done

        def _download_worker():
            try:
                if cancel_ev and cancel_ev.is_set():
                    raise RuntimeError("download cancelled")
                snapshot_download(**dl_kwargs)
            finally:
                bg_done.set()

        job = asyncio.create_task(asyncio.to_thread(_download_worker))
        try:
            while not job.done():
                await asyncio.sleep(1.0)
                if cancel_ev and cancel_ev.is_set():
                    raise asyncio.CancelledError()
                have = self._scan_bytes(target)
                self._set(repo, revision, "downloading", min(0.99, have / total))
            await job
        except asyncio.CancelledError:
            if cancel_ev:
                cancel_ev.set()
            raise
        if cancel_ev and cancel_ev.is_set():
            raise asyncio.CancelledError()
        self._archive_licences(repo, revision, target)
        self._set(repo, revision, "verifying", 0.99)
        verify_done = threading.Event()
        self._bg_events[k] = verify_done

        def _verify_worker():
            try:
                return self._verify(target, files, cancel_ev)
            finally:
                verify_done.set()

        bad = await asyncio.to_thread(_verify_worker)
        if cancel_ev and cancel_ev.is_set():
            raise asyncio.CancelledError()
        if bad:
            raise RuntimeError(f"sha256 mismatch after download: {', '.join(bad[:5])}")
        partial.unlink(missing_ok=True)

    @staticmethod
    def _scan_bytes(target: Path) -> int:
        total = 0
        try:
            for f in target.rglob("*"):
                if ".cache" in f.parts or f.name == ".partial":
                    continue
                try:
                    if f.is_file():
                        total += f.stat().st_size
                except OSError:
                    continue
        except OSError:
            pass
        return total

    @staticmethod
    def _verify(target: Path, files, cancel_ev: threading.Event | None = None) -> list[str]:
        bad = []
        for f in files:
            if cancel_ev and cancel_ev.is_set():
                raise RuntimeError("verification cancelled")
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
                    if cancel_ev and cancel_ev.is_set():
                        raise RuntimeError("verification cancelled")
                    h.update(chunk)
            if h.hexdigest() != want:
                bad.append(f.rfilename)
        return bad

    def cancel(self, repo: str, revision: str) -> bool:
        k = dl_key(repo, revision)
        active = False
        ev = self._cancel_events.get(k)
        if ev is not None:
            ev.set()
            active = True
        proc = self._procs.get(k)
        if proc is not None and proc.poll() is None:
            _terminate_proc(proc)
            active = True
        t = self._tasks.get(k)
        if t and not t.done():
            t.cancel()
            active = True
        return active

    def delete(self, repo: str, revision: str, in_use: bool, *, require_declared: bool = True) -> None:
        if (
            not isinstance(repo, str) or not isinstance(revision, str)
            or not repo or not revision
            or "\\" in repo or "\\" in revision
            or ".." in repo or ".." in revision
            or repo.startswith("/") or revision.startswith("/")
        ):
            raise APIError(400, "invalid_request_error", "invalid repo or revision")
        root = self.s.models_dir.resolve()
        raw_p = self.path(repo, revision)
        p = raw_p.resolve()
        if p == root or not p.is_relative_to(root):
            raise APIError(400, "invalid_request_error", "invalid model path")
        if in_use:
            raise APIError(409, "invalid_request_error", f"{repo} is used by a running instance; stop it first")
        k = dl_key(repo, revision)
        t = self._tasks.get(k)
        if t and not t.done():
            raise APIError(409, "invalid_request_error", f"{repo} is currently downloading or quantizing; cancel it first")
        proc = self._procs.get(k)
        if proc is not None and proc.poll() is None:
            raise APIError(409, "invalid_request_error", f"{repo} quantize process is still stopping; try again shortly")
        bg = self._bg_events.get(k)
        if bg is not None and not bg.is_set():
            bg.wait(timeout=2.0)
            if not bg.is_set():
                raise APIError(409, "invalid_request_error",
                               f"{repo} background download/quantize thread is still stopping; try again shortly")
        if require_declared and not self.find_declared(repo, revision):
            raise APIError(404, "not_found_error", f"{repo}@{revision} is not declared by any installed plugin")
        self._bg_events.pop(k, None)
        self._cancel_events.pop(k, None)
        if raw_p.is_symlink():
            raw_p.unlink()
        elif p.exists():
            if p == root or not p.is_relative_to(root):
                raise APIError(400, "invalid_request_error", "invalid model path")
            shutil.rmtree(p)
        self.db.execute("DELETE FROM downloads WHERE key=?", (k,))
        self.db.event("download.delete", {"repo": repo, "revision": revision})

    async def shutdown(self) -> None:
        for ev in list(self._cancel_events.values()):
            ev.set()
        for proc in list(self._procs.values()):
            _terminate_proc(proc)
        tasks = list(self._tasks.values())
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._procs.clear()
        self._cancel_events.clear()
