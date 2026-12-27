"""Plugin store: browse the signed index, review, install, update, roll back, remove (plan sections 3b and 7b).

Review before install, always: fetching runs nothing. The review shows the manifest, permissions, licences, the exact
build steps (``build/build.sh``), the diff to the installed version (files + CHANGELOG), the trust level and the
commit. After approval Moatgate installs the code, runs the plugin's fake self-test (start the fake runner, wait for
ready, stop it cleanly), and only then marks the version active so it can go into a plan. No automatic updates.

Builds (``build.kind: runtime | compile``) are a TODO for phase 1a/2: in fake mode they are skipped and the review
says so. Installing a plugin means trusting its authors: the UI says that.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

from ..config import Settings
from ..control.supervisor import Instance, Supervisor
from ..db import DB
from ..env_util import clean_subprocess_env
from ..errors import APIError
from ..plugins.manifest import ID_RE, ManifestError, load_manifest
from ..plugins.registry import Registry
from .fetch import FetchError, diff_trees, fetch_fake, fetch_git, has_symlinks, manifest_sha256, tree_hash_dir
from .fit import _ver, fit_release, latest, matrix
from .index import IndexClient, IndexSource, load_keys, validate_index_name, validate_index_url

log = logging.getLogger("moatgate.store")
TRUST_NOTE = ("Plugins contain code that runs on this machine with access to the cards. A review checks the manifest, "
              "licences, build steps and the commit pin; it does not audit all of the code. Installing a plugin "
              "means trusting its authors.")


def _validate_pid(pid: str) -> str:
    if not isinstance(pid, str) or not ID_RE.match(pid):
        raise APIError(400, "invalid_request_error", f"invalid plugin id: {pid!r}")
    return pid


def _validate_ver(ver: str) -> str:
    if not isinstance(ver, str) or not ver or "/" in ver or "\\" in ver or ".." in ver or ver.startswith("."):
        raise APIError(400, "invalid_request_error", f"invalid plugin version: {ver!r}")
    return ver


def _safe_child(base: Path, *parts: str) -> Path:
    root = base.resolve()
    target = base.joinpath(*parts).resolve()
    if target == root or not target.is_relative_to(root):
        raise APIError(400, "invalid_request_error", "invalid plugin path")
    return target


class PluginStore:
    def __init__(self, settings: Settings, db: DB, registry: Registry, supervisor: Supervisor, core):
        self.s = settings
        self.db = db
        self.reg = registry
        self.sup = supervisor
        self.core = core
        sources = [IndexSource("official", ",".join(settings.index_urls), load_keys(settings.index_pubkeys), True)]
        for i, x in enumerate(json.loads(db.get_meta("extra_indexes") or "[]")):
            from ..minisign import load_public_key
            try:
                ename = validate_index_name(x.get("name") or f"extra{i}", allow_official=False)
                sources.append(IndexSource(ename, x["url"], [load_public_key(x["pubkey"])],
                                           False))
            except Exception as e:  # noqa: BLE001
                log.warning("extra index %s unusable: %s", x.get("url"), e)
        self.index = IndexClient(settings.index_dir, sources)
        self.staging = settings.plugins_dir / ".staging"
        self.selftests: dict[str, dict] = {}
        self._reviewed: dict[str, dict] = {}

    # ------------------------------------------------------------------ browse
    def refresh(self) -> dict:
        self.index.refresh()
        return self.index_status()

    def index_status(self) -> dict:
        return {name: {"url": st.source, "checked": st.checked, "verified_at": st.verified_at, "error": st.error,
                       "trusted_comment": st.trusted_comment, "plugins": len(st.data.get("plugins", []))}
                for name, st in self.index.states.items()}

    def _disk_free_gb(self) -> float | None:
        try:
            return shutil.disk_usage(self.s.data_dir).free / 1e9
        except OSError:
            return None

    def installed_versions(self, pid: str) -> list[str]:
        _validate_pid(pid)
        return [r["version"] for r in self.db.all("SELECT version FROM plugin_installs WHERE id=? ORDER BY installed",
                                                  (pid,))]

    def browse(self, modality: str | None = None, q: str | None = None, fits_only: bool = False) -> list[dict]:
        inv = self.core.inventory()
        busy = self.core.controller.busy_cards()
        disk = self._disk_free_gb()
        out = []
        for e in self.index.entries():
            if modality and e.get("modality") != modality:
                continue
            if q:
                hay = " ".join([e["id"], e.get("name", ""), e.get("summary", ""), e.get("maintainer", ""),
                                " ".join(m.get("repo", "") for m in e.get("models", []))]).lower()
                if q.lower() not in hay:
                    continue
            rel = latest(e)
            fit = fit_release(e, rel, inv, busy, disk) if rel else {"status": "no", "topologies": []}
            if fits_only and fit["status"] not in ("fits_now", "fits_other_plan"):
                continue
            inst = self.reg.get(e["id"])
            installed = inst.manifest.version if inst and inst.source == "installed" else None
            out.append({
                "id": e["id"], "name": e.get("name", e["id"]), "summary": e.get("summary", ""),
                "modality": e.get("modality"), "repo": e.get("repo"), "maintainer": e.get("maintainer"),
                "trust": e.get("trust", "community"), "third_party_index": e.get("_third_party", False),
                "code_licence": e.get("code_licence"), "models": e.get("models", []),
                "latest": rel, "fit": fit, "installed": installed,
                "local_override": bool(inst and inst.source == "local"),
                "update_available": bool(installed and rel and _ver(rel["version"]) > _ver(installed)),
            })
        return out

    def what_runs(self) -> list[dict]:
        from ..control.inventory import fake_inventory
        inv = self.core.inventory()
        invs = {0: inv}
        for n in (1, 2, 3, 4):
            invs[n] = inv if len(inv.cards) >= n else fake_inventory(0)
        return matrix(self.index.entries(), invs, self._disk_free_gb())

    # ------------------------------------------------------------------ review
    def _release(self, pid: str, version: str | None) -> tuple[dict, dict]:
        e = self.index.entry(pid)
        if not e:
            raise APIError(404, "not_found_error", f"plugin '{pid}' is not in the index")
        rel = latest(e) if not version else next((r for r in e.get("releases", []) if r["version"] == version), None)
        if not rel:
            raise APIError(404, "not_found_error", f"plugin '{pid}' has no release {version}")
        if rel.get("yanked"):
            raise APIError(400, "invalid_request_error", f"{pid} {rel['version']} is yanked and can't be installed")
        return e, rel

    async def review(self, pid: str, version: str | None) -> dict:
        _validate_pid(pid)
        e, rel = self._release(pid, version)
        ver = _validate_ver(rel["version"])
        dest = _safe_child(self.staging, f"{pid}-{ver}")
        try:
            if self.s.fake:
                f = await asyncio.to_thread(fetch_fake, pid, self.s.fake_plugin_sources, rel.get("commit"), dest,
                                            rel.get("tree_sha256"))
            else:
                f = await asyncio.to_thread(fetch_git, e["repo"], rel["commit"], dest, rel.get("tree_sha256"))
        except FetchError as ex:
            raise APIError(400, "invalid_request_error", f"fetch refused: {ex}")
        notes = list(f.notes)
        mf = dest / "moatgate.yaml"
        try:
            m = load_manifest(mf)
        except ManifestError as ex:
            raise APIError(400, "invalid_request_error", f"manifest invalid: {ex}")
        if m.id != pid or m.version != ver:
            raise APIError(400, "invalid_request_error", f"manifest says {m.id} {m.version}, index says {pid} "
                                                         f"{ver}")
        mf_sha = manifest_sha256(mf)
        if rel.get("manifest_sha256") and f.verified and mf_sha != rel["manifest_sha256"]:
            raise APIError(400, "invalid_request_error", "manifest sha256 does not match the index")
        self._reviewed[f"{pid}-{ver}"] = {
            "verified": bool(f.verified),
            "tree_sha256": tree_hash_dir(dest),
            "manifest_sha256": mf_sha,
            "commit": f.commit,
        }
        installed = self.reg.get(pid)
        old = installed.path if installed and installed.source == "installed" else None
        build_sh = dest / "build" / "build.sh"
        changelog = dest / "CHANGELOG.md"
        if m.build.kind in ("runtime", "compile"):
            notes.append(f"build kind '{m.build.kind}': runs build/build.sh on install"
                         + (" [simulated in fake mode]" if self.s.fake else ""))
        return {
            "id": pid, "version": rel["version"], "trust": e.get("trust", "community"),
            "third_party_index": e.get("_third_party", False), "repo": e.get("repo"), "commit": f.commit,
            "commit_url": f"{e.get('repo')}/tree/{f.commit}" if f.commit and e.get("repo") else None,
            "tree_sha256": f.tree_sha256, "verified": f.verified, "notes": notes,
            "manifest": m.model_dump(by_alias=True), "permissions": m.permissions.model_dump(),
            "licence": m.licence.model_dump(), "models": [w.model_dump() for w in m.models],
            "build": m.build.model_dump(), "build_sh": build_sh.read_text(encoding="utf-8") if build_sh.is_file()
            else None, "changelog": changelog.read_text(encoding="utf-8")[:20000] if changelog.is_file() else None,
            "installed_version": installed.manifest.version if installed else None,
            "diff": diff_trees(old, dest) if old else None, "trust_note": TRUST_NOTE,
        }

    # ------------------------------------------------------------------ install / update
    async def install(self, pid: str, version: str | None, approved: bool, principal: str) -> dict:
        _validate_pid(pid)
        if not approved:
            raise APIError(400, "invalid_request_error", "review the plugin and approve it first (approve: true)")
        e, rel = self._release(pid, version)
        ver = _validate_ver(rel["version"])
        dest = _safe_child(self.staging, f"{pid}-{ver}")
        rev_key = f"{pid}-{ver}"
        if not (dest / "moatgate.yaml").is_file() or rev_key not in self._reviewed:
            await self.review(pid, ver)
        if has_symlinks(dest):
            raise APIError(400, "invalid_request_error", "staged plugin contains forbidden symlinks")
        mf = dest / "moatgate.yaml"
        try:
            m = load_manifest(mf)
        except ManifestError as ex:
            raise APIError(400, "invalid_request_error", f"manifest invalid: {ex}")
        if m.id != pid or m.version != ver:
            raise APIError(400, "invalid_request_error", f"manifest says {m.id} {m.version}, index says {pid} {ver}")
        actual_tree = tree_hash_dir(dest)
        actual_mf = manifest_sha256(mf)
        rev = self._reviewed.get(rev_key) or {}
        if actual_tree != rev.get("tree_sha256") or actual_mf != rev.get("manifest_sha256"):
            raise APIError(400, "invalid_request_error",
                           "staged plugin files changed after review; re-review before installing")
        if not self.s.fake or rev.get("verified"):
            if rel.get("tree_sha256") and actual_tree != rel["tree_sha256"]:
                raise APIError(400, "invalid_request_error",
                               "staged plugin tree hash does not match the signed index")
            if rel.get("manifest_sha256") and actual_mf != rel["manifest_sha256"]:
                raise APIError(400, "invalid_request_error",
                               "staged plugin manifest sha256 does not match the signed index")
        if self.core.controller.busy:
            raise APIError(409, "invalid_request_error", "a plan switch is running; install after it")
        if self.in_plan(pid):
            raise APIError(409, "invalid_request_error", f"{pid} is in the active plan; apply a plan without it first")
        final = _safe_child(self.s.plugins_dir, pid, ver)
        if final.exists():
            shutil.rmtree(final)
        final.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dest), str(final))
        self._reviewed.pop(rev_key, None)
        build_res = None
        if m.build.kind in ("runtime", "compile"):
            build_res = await self.core.builder.build(pid, ver, m, final, principal)
            if not build_res["ok"]:
                raise APIError(500, "api_error",
                               f"plugin build failed: {build_res.get('error')} (log: {build_res.get('log_path')})")
        self.db.execute("INSERT OR REPLACE INTO plugin_installs(id,version,source,trust,commit_sha,tree_sha256,"
                        "installed,approved_by) VALUES(?,?,?,?,?,?,?,?)",
                        (pid, ver, e.get("repo", ""), e.get("trust", "community"), rel.get("commit"),
                         tree_hash_dir(final), time.time(), principal))
        # Record licence notice state (reset operator acceptance if licence_name changes or hosted_service becomes notice).
        existing_notice = self.db.one(
            "SELECT only_me,operator_terms_accepted,hosted_service,licence_name "
            "FROM licence_notices WHERE plugin_id=?",
            (pid,),
        )
        only_me = existing_notice["only_me"] if existing_notice else 1
        if existing_notice:
            licence_changed = existing_notice["licence_name"] != m.licence.spdx
            became_notice = (
                m.licence.hosted_service == "notice"
                and existing_notice["hosted_service"] != "notice"
            )
            terms_ok = 0 if (licence_changed or became_notice) else existing_notice["operator_terms_accepted"]
        else:
            terms_ok = 0
        self.db.execute(
            "INSERT OR REPLACE INTO licence_notices(plugin_id,version,licence_name,hosted_service,osi,"
            "attribution,ai_disclosure,only_me,operator_terms_accepted,notice_path,reviewed_by,reviewed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, ver, m.licence.spdx, m.licence.hosted_service, int(bool(m.licence.osi)),
             int(bool(m.licence.attribution)), int(bool(m.licence.ai_disclosure)), only_me, terms_ok,
             str(final / "LICENCE") if (final / "LICENCE").is_file() else "", principal, time.time()),
        )
        self.db.event("plugin.install", {"id": pid, "version": ver, "trust": e.get("trust")}, principal)
        test = await self.selftest(pid, ver, m, final)
        if test["ok"]:
            self.activate(pid, ver)
        out = {"id": pid, "version": ver, "selftest": test, "active": test["ok"]}
        if build_res:
            out["build"] = build_res
        return out

    def activate(self, pid: str, ver: str) -> None:
        _validate_pid(pid)
        _validate_ver(ver)
        self.db.execute("INSERT INTO plugin_active(id,version) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET "
                        "version=excluded.version", (pid, ver))
        _safe_child(self.s.plugins_dir, pid, "active").write_text(ver, encoding="utf-8")
        self.reg.scan()

    async def selftest(self, pid: str, ver: str, m, path: Path) -> dict:
        """Fake self-test: start the fake runner (no cards), wait for ready, stop, require a clean close.
        TODO(phase 2): run the plugin's tests/fake (pytest) and, on request, tests/smoke on cards."""
        if not m.fake:
            return {"ok": True, "detail": "plugin has no fake mode; self-test skipped"}
        from ..plugins.registry import Plugin
        topo = next((t for t in m.topologies if t.cards == 0), m.topologies[0])
        with tempfile.TemporaryDirectory(prefix=f"moatgate-smoke-{pid}-", ignore_cleanup_errors=True) as tmp_cache:
            inst = Instance(
                plugin=Plugin(m, path, "installed", "selftest"),
                topology=topo,
                cards=[],
                extra_env={"MOATGATE_CACHE_DIR": tmp_cache},
            )
            res, clean = "error", False
            try:
                self.sup.start(inst, fake=True)
                res = await self.sup.wait_ready(inst, 60, fake=True)
                clean = await self.sup.stop(inst, 15)
            except Exception as ex:  # noqa: BLE001
                res, clean = f"error: {ex}", False
            finally:
                if inst.alive():
                    try:
                        await self.sup.stop(inst, 15)
                    except Exception:  # noqa: BLE001
                        pass
        ok = res == "ready" and clean
        out = {"ok": ok, "detail": f"fake runner: {res}, close {'clean' if clean else 'unclean'}",
               "log_tail": list(inst.tail)[-20:]}
        self.selftests[f"{pid}@{ver}"] = out
        self.db.event("plugin.selftest", {"id": pid, "version": ver, "ok": ok})
        return out

    async def run_smoke(self, pid: str, principal: str = "admin") -> dict:
        """Run on-demand smoke checks: fake runner check + plugin tests/fake (and tests/smoke on real cards)."""
        _validate_pid(pid)
        p = self.reg.get(pid)
        if not p:
            raise APIError(404, "not_found_error", f"plugin '{pid}' is not installed")
        if self.core.controller.busy:
            raise APIError(409, "invalid_request_error", "a plan switch is running; run smoke test after it")
        import sys
        steps: list[dict] = []
        overall_ok = True

        # 1. Control-plane fake runner handshake test if fake supported
        if p.manifest.fake:
            st = await self.selftest(pid, p.manifest.version, p.manifest, p.path)
            steps.append({"name": "runner_selftest", **st})
            if not st["ok"]:
                overall_ok = False

        # 2. Plugin pytest suite: tests/fake always; tests/smoke on real hardware if present
        suites = ["tests/fake"]
        if not self.s.fake:
            suites.append("tests/smoke")
        for suite in suites:
            target_dir = p.path / suite
            if not target_dir.is_dir():
                continue
            with tempfile.TemporaryDirectory(prefix=f"moatgate-smoke-pytest-{pid}-") as tmp_cache:
                suite_env = {"PYTHONUNBUFFERED": "1"}
                if suite == "tests/fake":
                    suite_env["MOATGATE_CACHE_DIR"] = tmp_cache
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "pytest", "-q", str(suite),
                    cwd=str(p.path),
                    env=clean_subprocess_env(suite_env, strict=(suite == "tests/fake")),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                try:
                    stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
                    rc = proc.returncode
                    text = stdout_b.decode("utf-8", errors="replace")
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    rc = -1
                    text = f"{suite} timed out after 120s"
            step_ok = rc == 0
            if not step_ok:
                overall_ok = False
            steps.append({"name": suite, "ok": step_ok, "returncode": rc,
                          "log_tail": text.splitlines()[-25:]})

        out = {
            "id": pid,
            "version": p.manifest.version,
            "ok": overall_ok,
            "steps": steps,
            "detail": f"{sum(1 for s in steps if s['ok'])}/{len(steps)} checks passed",
        }
        self.db.event("plugin.smoke", {"id": pid, "version": p.manifest.version, "ok": overall_ok}, principal)
        return out

    def in_plan(self, pid: str) -> bool:
        ctl = self.core.controller
        cur = ctl.current_plan.assignments if ctl.current_plan else []
        return any(a.plugin == pid for a in cur) or any(i.plugin.id == pid for i in ctl.actual.values())

    def rollback(self, pid: str, ver: str, principal: str) -> dict:
        _validate_pid(pid)
        _validate_ver(ver)
        if ver not in self.installed_versions(pid):
            raise APIError(404, "not_found_error", f"{pid} {ver} is not installed")
        if self.in_plan(pid):
            raise APIError(409, "invalid_request_error", f"{pid} is in the active plan; apply a plan without it first")
        self.activate(pid, ver)
        self.db.event("plugin.rollback", {"id": pid, "version": ver}, principal)
        return {"id": pid, "active": ver}

    def remove(self, pid: str, delete_caches: bool, delete_weights: bool, principal: str) -> dict:
        _validate_pid(pid)
        if self.in_plan(pid):
            raise APIError(409, "invalid_request_error", f"{pid} is in the active plan; apply a plan without it first")
        p = self.reg.get(pid)
        if p and p.source == "local":
            raise APIError(400, "invalid_request_error", f"{pid} is a local dev folder; remove the folder instead")
        removed = {"code": False, "caches": False, "weights": []}
        models = p.manifest.models if p else []
        if delete_weights and models:
            still = {
                (w.repo, w.revision)
                for oid, pl in self.reg.plugins.items()
                if oid != pid
                for w in pl.manifest.models
            }
            for w in models:
                if (w.repo, w.revision) not in still:
                    self.core.downloads.delete(w.repo, w.revision, in_use=False, require_declared=False)
                    removed["weights"].append(w.repo)
        d = _safe_child(self.s.plugins_dir, pid)
        if d.exists():
            shutil.rmtree(d)
            removed["code"] = True
        self.db.execute("DELETE FROM plugin_installs WHERE id=?", (pid,))
        self.db.execute("DELETE FROM plugin_active WHERE id=?", (pid,))
        cache_d = _safe_child(self.s.cache_dir, pid)
        if delete_caches and cache_d.exists():
            shutil.rmtree(cache_d)
            removed["caches"] = True
        self.reg.scan()
        self.db.event("plugin.remove", {"id": pid, **removed}, principal)
        return removed

    def add_extra_index(self, name: str, url: str, pubkey: str) -> None:
        from ..minisign import load_public_key
        name = validate_index_name(name, allow_official=False)
        allow_insecure = os.environ.get("MOATGATE_ALLOW_INSECURE_INDEX", "").strip().lower() in ("1", "true", "yes")
        url = validate_index_url(url, allow_insecure=allow_insecure)
        load_public_key(pubkey)  # validate
        cur = json.loads(self.db.get_meta("extra_indexes") or "[]")
        cur = [x for x in cur if x["url"] != url and x.get("name") != name] + [
            {"name": name, "url": url, "pubkey": pubkey}
        ]
        self.db.set_meta("extra_indexes", json.dumps(cur))
