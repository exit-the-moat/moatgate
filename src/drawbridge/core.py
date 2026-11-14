"""The control-plane services, created once per app."""

from __future__ import annotations

from fastapi import FastAPI

from . import PLUGIN_API
from .config import Settings
from .db import DB


class Core:
    def __init__(self, settings: Settings, db: DB):
        self.settings = settings
        self.db = db
        self.plugin_api = PLUGIN_API
        self.controller = None

    def mount(self, app: FastAPI) -> None:
        pass

    async def start(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass
