"""Async job manager for long-running modalities (video and music generation, plan section 3)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

from ..errors import APIError
from .router import Target

log = logging.getLogger("moatgate.jobs")

JOB_PREFIX = {"video": "vid", "music": "mus"}
RUNNER_ROUTE = {"video": "/v1/videos", "music": "/v1/audio/music"}
OUTPUT_SUBDIR = {"video": "video", "music": "audio"}
DEFAULT_EXT = {"video": "mp4", "music": "wav"}


BLOB_REQUEST_KEYS = frozenset({
    "image", "images", "input_image", "input_images", "input_video",
    "mask", "ref", "refs", "audio", "input_audio",
})


class JobManager:
    """Tracks async video and music generation jobs in SQLite and runs them on loaded runners."""

    def __init__(self, core):
        self.core = core
        self._tasks: dict[str, asyncio.Task] = {}
        self._targets: dict[str, Target] = {}

    def reconcile_interrupted(self) -> int:
        """Mark any stale queued/running jobs left over from a prior crash/restart as failed."""
        rows = self.core.db.all("SELECT id, kind FROM jobs WHERE status IN ('queued', 'running')")
        if not rows:
            return 0
        now = time.time()
        self.core.db.execute(
            "UPDATE jobs SET status='failed', detail='interrupted by server restart', "
            "error='interrupted by server restart', updated=?, finished=? "
            "WHERE status IN ('queued', 'running')",
            (now, now),
        )
        for r in rows:
            self.core.db.event(f"job.{r['kind']}.interrupted", {"id": r["id"]})
        log.warning("reconciled %d interrupted job(s) from prior run", len(rows))
        return len(rows)

    def _row_to_dict(self, row) -> dict[str, Any]:
        req = json.loads(row["request_json"])
        res = json.loads(row["result_json"]) if row["result_json"] else None
        return {
            "id": row["id"],
            "object": f"{row['kind']}.job",
            "kind": row["kind"],
            "model": row["model"],
            "plugin": row["plugin_id"],
            "status": row["status"],
            "progress": row["progress"],
            "detail": row["detail"],
            "request": {k: v for k, v in req.items() if k not in BLOB_REQUEST_KEYS},
            "result": res,
            "error": row["error"],
            "principal": row["principal"],
            "created": row["created"],
            "updated": row["updated"],
            "finished": row["finished"],
        }

    def submit(self, kind: str, model: str, body: dict[str, Any], target: Target, principal: str,
               base_url: str) -> dict[str, Any]:
        """Persist a new job row and schedule execution against ``target``."""
        prefix = JOB_PREFIX[kind]
        job_id = f"{prefix}_{uuid.uuid4().hex[:12]}"
        now = time.time()
        self.core.db.execute(
            "INSERT INTO jobs(id,kind,model,plugin_id,status,progress,detail,request_json,principal,created,updated) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, kind, model, target.plugin.id, "queued", 0.0, "queued", json.dumps(body), principal, now, now),
        )
        self.core.db.event(f"job.{kind}.submit", {"id": job_id, "model": model}, principal)
        self._targets[job_id] = target
        task = asyncio.create_task(self._run(job_id, kind, body, target, base_url, principal))
        self._tasks[job_id] = task
        return self.get(job_id, kind)  # type: ignore[return-value]

    async def _poll_progress(self, job_id: str, inst_base_url: str) -> None:
        while True:
            await asyncio.sleep(0.15)
            try:
                r = await self.core.gateway.http.get(f"{inst_base_url}/jobs/{job_id}", timeout=2.0)
                if r.status_code == 200:
                    st = r.json()
                    prog = max(0.05, min(0.95, float(st.get("progress", 0.1))))
                    detail = str(st.get("detail") or f"step {st.get('step', '?')}/{st.get('total_steps', '?')}")
                    self.core.db.execute(
                        "UPDATE jobs SET progress=?, detail=?, updated=? WHERE id=? AND status='running'",
                        (prog, detail, time.time(), job_id),
                    )
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001
                pass

    async def _run(self, job_id: str, kind: str, body: dict[str, Any], target: Target, base_url: str,
                   principal: str = "system") -> None:
        inst = target.instance
        route = RUNNER_ROUTE[kind]
        subdir = OUTPUT_SUBDIR[kind]
        poll_task: asyncio.Task | None = None
        try:
            async with self.core.gateway.slot(inst):
                now = time.time()
                self.core.db.execute(
                    "UPDATE jobs SET status='running', progress=0.1, detail='running on card(s)', updated=? WHERE id=?",
                    (now, job_id),
                )
                req_body = {**body, "_job_id": job_id}
                poll_task = asyncio.create_task(self._poll_progress(job_id, inst.base_url))
                try:
                    resp = await self.core.gateway.http.post(
                        inst.base_url + route, json=req_body, headers={"X-Moatgate-Job-Id": job_id},
                    )
                finally:
                    poll_task.cancel()
                    try:
                        await poll_task
                    except asyncio.CancelledError:
                        pass
                if resp.status_code >= 400:
                    err = self.core.gateway.runner_error(resp)
                    raise RuntimeError(err.message)
                data = resp.json()
            raw_b64 = data.get("b64_data") or data.get("b64_json")
            if not raw_b64:
                raise RuntimeError("runner returned no output payload (missing b64_data)")
            ext = str(data.get("ext") or DEFAULT_EXT[kind]).lstrip(".")
            if "/" in ext or "\\" in ext or ".." in ext:
                ext = DEFAULT_EXT[kind]
            out_dir = self.core.settings.outputs_dir / subdir
            out_dir.mkdir(parents=True, exist_ok=True)
            filename = f"{job_id}.{ext}"
            out_path = out_dir / filename
            mime = data.get("mime_type") or ("video/mp4" if kind == "video" else "audio/wav")
            meta = {
                "ai_generated": bool(data.get("ai_generated", True)),
                "model": target.name,
                "plugin": target.plugin.id,
                "kind": kind,
                "prompt": body.get("prompt") or body.get("caption") or "",
                "seed": data.get("seed") or body.get("seed"),
                "job_id": job_id,
                "created": time.time(),
            }
            cur_row = self.core.db.one("SELECT status FROM jobs WHERE id=?", (job_id,))
            if not cur_row or cur_row["status"] == "cancelled":
                return
            from .provenance import apply_provenance, record_output
            apply_provenance(out_path, base64.b64decode(raw_b64), mime, meta)
            result: dict[str, Any] = {
                "url": f"{base_url}/outputs/{subdir}/{filename}",
                "filename": filename,
                "mime_type": mime,
                "ai_generated": bool(data.get("ai_generated", True)),
            }
            poster_path: Path | None = None
            poster_b64 = data.get("poster_b64")
            if poster_b64:
                img_dir = self.core.settings.outputs_dir / "images"
                img_dir.mkdir(parents=True, exist_ok=True)
                poster_name = f"{job_id}_poster.png"
                poster_path = img_dir / poster_name
                poster_path.write_bytes(base64.b64decode(poster_b64))
                result["poster_url"] = f"{base_url}/outputs/images/{poster_name}"
            for k in ("duration_s", "width", "height", "frames", "fps", "sample_rate", "channels", "seed", "task",
                      "fake"):
                if k in data and data[k] is not None:
                    result[k] = data[k]
            cur_row = self.core.db.one("SELECT status FROM jobs WHERE id=?", (job_id,))
            if not cur_row or cur_row["status"] == "cancelled":
                out_path.unlink(missing_ok=True)
                out_path.with_name(out_path.name + ".meta.json").unlink(missing_ok=True)
                if poster_path:
                    poster_path.unlink(missing_ok=True)
                return
            record_output(
                self.core.db,
                out_id=job_id,
                kind=kind,
                model=target.name,
                prompt=str(meta["prompt"]),
                path=out_path,
                mime=mime,
                metadata={**meta, **{k: result[k] for k in ("duration_s", "width", "height", "frames", "fps")
                                    if k in result}},
                principal=principal,
                poster_path=poster_path,
            )
            done = time.time()
            self.core.db.execute(
                "UPDATE jobs SET status='completed', progress=1.0, detail='completed', result_json=?, updated=?, "
                "finished=? WHERE id=? AND status != 'cancelled'",
                (json.dumps(result), done, done, job_id),
            )
            self.core.db.event(f"job.{kind}.completed", {"id": job_id, "model": target.name})
        except asyncio.CancelledError:
            now = time.time()
            self.core.db.execute(
                "UPDATE jobs SET status='cancelled', detail='cancelled', error='cancelled', updated=?, finished=? "
                "WHERE id=?",
                (now, now, job_id),
            )
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("job %s (%s) failed: %s", job_id, kind, e)
            now = time.time()
            self.core.db.execute(
                "UPDATE jobs SET status='failed', detail='failed', error=?, updated=?, finished=? WHERE id=?",
                (str(e)[:1000], now, now, job_id),
            )
            self.core.db.event(f"job.{kind}.failed", {"id": job_id, "error": str(e)[:300]})
        finally:
            self._tasks.pop(job_id, None)
            self._targets.pop(job_id, None)

    def get(self, job_id: str, kind: str | None = None) -> dict[str, Any] | None:
        if kind:
            row = self.core.db.one("SELECT * FROM jobs WHERE id=? AND kind=?", (job_id, kind))
        else:
            row = self.core.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        return self._row_to_dict(row) if row else None

    def list(self, kind: str | None = None, limit: int = 50, principal: str | None = None) -> list[dict[str, Any]]:
        if kind and principal is not None:
            rows = self.core.db.all(
                "SELECT * FROM jobs WHERE kind=? AND principal=? ORDER BY created DESC LIMIT ?",
                (kind, principal, limit),
            )
        elif kind:
            rows = self.core.db.all("SELECT * FROM jobs WHERE kind=? ORDER BY created DESC LIMIT ?", (kind, limit))
        elif principal is not None:
            rows = self.core.db.all(
                "SELECT * FROM jobs WHERE principal=? ORDER BY created DESC LIMIT ?",
                (principal, limit),
            )
        else:
            rows = self.core.db.all("SELECT * FROM jobs ORDER BY created DESC LIMIT ?", (limit,))
        return [self._row_to_dict(r) for r in rows]

    def cancel(self, job_id: str, kind: str | None = None) -> dict[str, Any]:
        cur = self.get(job_id, kind)
        if not cur:
            raise APIError(404, "not_found_error", f"job '{job_id}' not found")
        t = self._tasks.pop(job_id, None)
        target = self._targets.pop(job_id, None)
        if t and not t.done():
            if target and self.core.gateway:
                async def _notify_runner():
                    try:
                        await self.core.gateway.http.post(f"{target.instance.base_url}/jobs/{job_id}/cancel",
                                                          timeout=2.0)
                    except Exception:  # noqa: BLE001
                        pass
                asyncio.create_task(_notify_runner())
            t.cancel()
            now = time.time()
            self.core.db.execute(
                "UPDATE jobs SET status='cancelled', detail='cancelled', error='cancelled', updated=?, finished=? "
                "WHERE id=?",
                (now, now, job_id),
            )
            return self.get(job_id) or {**cur, "status": "cancelled"}
        res = cur.get("result") or {}
        if res.get("filename"):
            sub = OUTPUT_SUBDIR[cur["kind"]]
            fp = Path(self.core.settings.outputs_dir / sub / res["filename"])
            fp.unlink(missing_ok=True)
            fp.with_name(fp.name + ".meta.json").unlink(missing_ok=True)
        if res.get("poster_url"):
            poster_name = str(res["poster_url"]).rsplit("/", 1)[-1]
            pp = Path(self.core.settings.outputs_dir / "images" / poster_name)
            pp.unlink(missing_ok=True)
            pp.with_name(pp.name + ".meta.json").unlink(missing_ok=True)
        self.core.db.execute("DELETE FROM outputs WHERE id=?", (job_id,))
        self.core.db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        return {"id": job_id, "deleted": True}

    async def shutdown(self) -> None:
        for t in list(self._tasks.values()):
            if not t.done():
                t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
