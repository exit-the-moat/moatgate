"""The control-plane services, created once per app."""

from __future__ import annotations

import asyncio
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

log = logging.getLogger("moatgate")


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
        from .gateway.jobs import JobManager
        self.jobs = JobManager(self)
        from .store.plugin_store import PluginStore
        from .store.updater import Updater
        self.store = PluginStore(settings, db, self.registry, self.supervisor, self)
        self.updater = Updater(self)
        from .control.storage import StorageManager
        from .control.telemetry import TelemetrySampler
        from .store.builder import PluginBuilder
        self.storage = StorageManager(self)
        self.builder = PluginBuilder(self)
        self.telemetry = TelemetrySampler(self)

    def inventory(self) -> Inventory:
        if self._inventory is None:
            s = self.settings
            inv = fake_inventory(s.fake_cards, s.fake_links) if s.fake else detect_inventory(card_links=s.card_links)
            self._inventory = apply_override(inv, self.db.get_meta("inventory_override"))
        return self._inventory

    def refresh_inventory(self) -> Inventory:
        self._inventory = None
        return self.inventory()

    async def inventory_async(self) -> Inventory:
        if self._inventory is not None:
            return self._inventory
        return await asyncio.to_thread(self.inventory)

    async def refresh_inventory_async(self) -> Inventory:
        return await asyncio.to_thread(self.refresh_inventory)

    def mount(self, app: FastAPI) -> None:
        from .api import manage
        app.include_router(manage.router)
        from .gateway import routes as gw
        gw.mount(app, self)
        from .api import plugins_api
        app.include_router(plugins_api.router)

    async def start(self) -> None:
        reconciled = self.downloads.reconcile()
        interrupted = self.jobs.reconcile_interrupted()
        await self.inventory_async()
        log.info("moatgate started (fake=%s, %d plugin(s), %d model weight dir(s) reconciled, %d interrupted job(s))",
                 self.settings.fake, len(self.registry.plugins), reconciled, interrupted)
        asyncio.get_running_loop().run_in_executor(None, self.store.refresh)  # verify the index in the background
        await self.updater.start()
        self.telemetry.start()

    async def shutdown(self) -> None:
        """SIGTERM handling like a plan switch: drain, stop every runner cleanly, then exit (plan section 7c)."""
        self.telemetry.shutdown()
        await self.controller.stop_all("shutdown")
        await self.jobs.shutdown()
        await self.downloads.shutdown()
        if self.gateway:
            await self.gateway.aclose()
        await self.updater.shutdown()
        await self.supervisor.aclose()
