"""The control-plane services, created once per app."""

from __future__ import annotations

import logging

from fastapi import FastAPI

from . import PLUGIN_API
from .config import Settings
from .control.controller import Controller
from .control.inventory import Inventory, apply_override, detect_inventory, fake_inventory
from .control.plans import PlanStore
from .control.supervisor import Supervisor
from .db import DB
from .plugins.registry import Registry
from .store.downloads import Downloads

log = logging.getLogger("drawbridge")


class Core:
    def __init__(self, settings: Settings, db: DB):
        self.settings = settings
        self.db = db
        self.plugin_api = PLUGIN_API
        self.registry = Registry(db, settings.plugins_dir, settings.dev_plugin_dirs)
        self.registry.scan()
        self.downloads = Downloads(settings, db, self.registry)
        self.plans = PlanStore(db)
        self.supervisor = Supervisor(settings, db)
        self._inventory: Inventory | None = None
        self.controller = Controller(settings, db, self.registry, self.supervisor, self.inventory,
                                     self.downloads.weights_ready)
        self.gateway = None
        self.store = None
        self.updater = None

    def inventory(self) -> Inventory:
        if self._inventory is None:
            s = self.settings
            inv = fake_inventory(s.fake_cards, s.fake_links) if s.fake else detect_inventory()
            self._inventory = apply_override(inv, self.db.get_meta("inventory_override"))
        return self._inventory

    def refresh_inventory(self) -> Inventory:
        self._inventory = None
        return self.inventory()

    def mount(self, app: FastAPI) -> None:
        from .api import manage
        app.include_router(manage.router)
        try:
            from .gateway import routes as gw
            gw.mount(app, self)
        except ImportError:
            pass
        try:
            from .api import plugins_api
            app.include_router(plugins_api.router)
        except ImportError:
            pass

    async def start(self) -> None:
        log.info("drawbridge started (fake=%s, %d plugin(s))", self.settings.fake, len(self.registry.plugins))
        if self.updater:
            await self.updater.start()

    async def shutdown(self) -> None:
        """SIGTERM handling like a plan switch: drain, stop every runner cleanly, then exit (plan section 7c)."""
        await self.controller.stop_all("shutdown")
        await self.downloads.shutdown()
        if self.gateway:
            await self.gateway.aclose()
        if self.updater:
            await self.updater.shutdown()
        await self.supervisor.aclose()
