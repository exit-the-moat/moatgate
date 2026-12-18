"""Fetch a plugin release at its pinned commit and check its tree hash (plan section 3b).

Why commit SHA + our own tree hash: GitHub doesn't promise byte-stable archives, so Moatgate fetches with ``git``,
checks out exactly the commit, computes the tree hash itself and compares it with the index entry.

Tree hash (also computed by the index CI, ``moatgate-index/tools/tree_hash.py``): sha256 over the sorted lines
``<path>\\0<sha256 of the file bytes>\\n`` for every file in the commit (blob bytes as stored in git, so a checkout's
line-ending conversion can't change it). For a plain folder (fake mode) the same over the files on disk, ``.git``
excluded.

Fetching runs nothing from the plugin.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..env_util import clean_subprocess_env

log = logging.getLogger("moatgate.fetch")
SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules", ".pytest_cache"}


class FetchError(Exception):
    pass


def _git(*args: str, cwd: Path | None = None) -> str:
    p = subprocess.run(["git", *args], cwd=str(cwd) if cwd else None, capture_output=True, timeout=600,
                       env=clean_subprocess_env({"GIT_TERMINAL_PROMPT": "0"}, strict=True))
    if p.returncode:
        raise FetchError(f"git {' '.join(args)}: {p.stderr.decode(errors='replace').strip()[-400:]}")
    return p.stdout.decode(errors="replace")


def tree_hash_git(repo: Path, commit: str) -> str:
    lines = []
    for row in _git("ls-tree", "-r", "--full-tree", commit, cwd=repo).splitlines():
        meta, path = row.split("\t", 1)
        mode, typ, sha = meta.split()
        if mode == "120000":
            raise FetchError(f"symlinks are not permitted in plugin repositories: {path}")
        if typ != "blob":
            continue
        blob = subprocess.run(["git", "cat-file", "blob", sha], cwd=str(repo), capture_output=True, check=True,
                              env=clean_subprocess_env({"GIT_TERMINAL_PROMPT": "0"}, strict=True)).stdout
        lines.append(f"{path}\0{hashlib.sha256(blob).hexdigest()}\n")
    return hashlib.sha256("".join(sorted(lines)).encode()).hexdigest()


def has_symlinks(root: Path) -> bool:
    for dp, dns, fns in os.walk(root, followlinks=False):
        for name in (*dns, *fns):
            if (Path(dp) / name).is_symlink():
                return True
    return False


def tree_hash_dir(root: Path) -> str:
    lines = []
    for dp, dns, fns in os.walk(root, followlinks=False):
        dns[:] = [d for d in dns if d not in SKIP_DIRS and not (Path(dp) / d).is_symlink()]
        for fn in fns:
            p = Path(dp) / fn
            if p.is_symlink():
                continue
            rel = p.relative_to(root).as_posix()
            lines.append(f"{rel}\0{hashlib.sha256(p.read_bytes()).hexdigest()}\n")
    return hashlib.sha256("".join(sorted(lines)).encode()).hexdigest()


def manifest_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass
class Fetched:
    path: Path
    commit: str | None
    tree_sha256: str
    verified: bool
    notes: list[str]


def fetch_git(repo_url: str, commit: str, dest: Path, expect_tree: str | None) -> Fetched:
    if not repo_url or repo_url.startswith("-"):
        raise FetchError(f"invalid repository URL: {repo_url!r}")
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", "--quiet", "--no-checkout", "--", repo_url, str(dest))
    _git("-c", "advice.detachedHead=false", "-c", "core.autocrlf=false", "checkout", "--quiet", commit, cwd=dest)
    head = _git("rev-parse", "HEAD", cwd=dest).strip()
    if head != commit:
        raise FetchError(f"checked out {head}, expected {commit}")
    th = tree_hash_git(dest, commit)
    notes = []
    if expect_tree and th != expect_tree:
        raise FetchError(f"tree hash mismatch: index says {expect_tree[:16]}…, fetched {th[:16]}…")
    if not expect_tree:
        notes.append("index entry has no tree hash")
    shutil.rmtree(dest / ".git", ignore_errors=True)
    return Fetched(dest, commit, th, bool(expect_tree), notes)


def fetch_fake(plugin_id: str, sources: list[Path], commit: str | None, dest: Path,
               expect_tree: str | None) -> Fetched:
    """Fake mode: the release's repo is not reachable (not published yet), so use a local source folder whose
    moatgate.yaml has this id. A git checkout of the pinned commit is used when the folder has it."""
    import yaml
    for root in sources:
        if not root.is_dir():
            continue
        for d in [root, *sorted(x for x in root.iterdir() if x.is_dir())]:
            mf = d / "moatgate.yaml"
            if not mf.is_file():
                continue
            try:
                if (yaml.safe_load(mf.read_text(encoding="utf-8")) or {}).get("id") != plugin_id:
                    continue
            except Exception:  # noqa: BLE001
                continue
            if commit and (d / ".git").exists():
                try:
                    f = fetch_git(str(d), commit, dest, expect_tree)
                    f.notes.append(f"fake mode: fetched from local repo {d}")
                    return f
                except FetchError as e:
                    log.info("fake fetch: %s has no commit %s (%s); copying the working tree", d, commit, e)
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(d, dest, ignore=shutil.ignore_patterns(*SKIP_DIRS))
            return Fetched(dest, None, tree_hash_dir(dest), False,
                           [f"fake mode: copied the working tree of {d}; commit and tree hash NOT verified"])
    raise FetchError(f"fake mode: no local source folder for plugin '{plugin_id}' "
                     f"(MOATGATE_FAKE_PLUGIN_SOURCES={[str(s) for s in sources]})")


def diff_trees(old: Path | None, new: Path) -> dict:
    def files(root: Path | None) -> dict[str, str]:
        if not root or not root.is_dir():
            return {}
        out = {}
        for dp, dns, fns in os.walk(root, followlinks=False):
            dns[:] = [d for d in dns if d not in SKIP_DIRS and not (Path(dp) / d).is_symlink()]
            for fn in fns:
                p = Path(dp) / fn
                if p.is_symlink():
                    continue
                out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
        return out
    a, b = files(old), files(new)
    return {"added": sorted(set(b) - set(a)), "removed": sorted(set(a) - set(b)),
            "changed": sorted(k for k in set(a) & set(b) if a[k] != b[k])}
