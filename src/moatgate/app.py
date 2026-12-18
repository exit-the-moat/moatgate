"""FastAPI application factory: wires the core services into ``app.state``."""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from . import __version__
from .auth import AuthStore, require_admin
from .config import Settings, load_settings
from .db import DB
from .errors import family_for, install_handlers, request_id
from .log import setup_logging

log = logging.getLogger("moatgate")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    setup_logging(settings.log_level)
    settings.ensure_dirs()

    from .core import Core  # services (registry, supervisor, controller, gateway, store, updater)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        await app.state.core.start()
        try:
            yield
        finally:
            await app.state.core.shutdown()

    app = FastAPI(title="Moatgate", version=__version__, lifespan=lifespan,
                  docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)
    db = DB(settings.db_path)
    app.state.settings = settings
    app.state.db = db
    app.state.auth = AuthStore(db)
    app.state.auth.bootstrap(settings.admin_password, log)
    app.state.core = Core(settings, db)
    install_handlers(app)

    @app.middleware("http")
    async def _request_id(request: Request, call_next):
        rid = request_id()
        request.state.request_id = rid
        request.state.api_family = family_for(request)
        resp = await call_next(request)
        resp.headers.setdefault("request-id", rid)
        return resp

    @app.get("/api/health")
    async def health():
        core = app.state.core
        return {"status": "ok", "version": core.updater.version, "fake": settings.fake, "plugin_api": core.plugin_api,
                "switching": core.controller.busy if core.controller else False, "links": settings.links}

    def _prom_escape(val: object) -> str:
        return str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics(request: Request):
        if not settings.metrics_public:
            await require_admin(request)
        core = app.state.core
        inv = await core.inventory_async()
        lines = [
            "# HELP moatgate_cards_total Number of cards in inventory",
            "# TYPE moatgate_cards_total gauge",
            f"moatgate_cards_total {len(inv.cards)}",
            "# HELP moatgate_instances_total Number of active runner instances",
            "# TYPE moatgate_instances_total gauge",
            f"moatgate_instances_total {len(core.controller.actual)}",
        ]
        for i in core.controller.actual.values():
            lbl = _prom_escape(i.key)
            mod = _prom_escape(i.plugin.manifest.modality)
            lines.append(f'moatgate_instance_ready{{instance="{lbl}",modality="{mod}"}} '
                         f'{1 if i.state == "ready" else 0}')
            lines.append(f'moatgate_instance_inflight{{instance="{lbl}"}} {i.inflight}')
            lines.append(f'moatgate_instance_waiting{{instance="{lbl}"}} {i.waiting}')
        for row in core.db.all("SELECT kind, status, COUNT(*) AS n FROM jobs GROUP BY kind, status"):
            rk = _prom_escape(row["kind"])
            rs = _prom_escape(row["status"])
            lines.append(f'moatgate_jobs_total{{kind="{rk}",status="{rs}"}} {row["n"]}')
        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")

    from .api import session
    app.include_router(session.router)
    app.state.core.mount(app)

    # The SPA (built by web/ into src/moatgate/static, or MOATGATE_STATIC)
    static = settings.static_dir or Path(__file__).parent / "static"

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.startswith(("api/", "v1/", "openai/", "anthropic/", "outputs/")) or path == "metrics":
            return JSONResponse({"detail": "not found"}, status_code=404)
        f = (static / path).resolve()
        if path and f.is_file() and static.resolve() in f.parents:
            return FileResponse(f)
        index = static / "index.html"
        if index.is_file():
            return FileResponse(index)
        return JSONResponse({"detail": "web UI not built (cd web && npm run build)"}, status_code=404)

    return app
