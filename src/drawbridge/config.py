"""Configuration from environment variables.

Everything with state lives under ``DRAWBRIDGE_DATA`` (plan section 2, storage layout). The defaults are the
container paths; for local development point ``DRAWBRIDGE_DATA`` at a folder in the checkout (``.data/``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _paths(name: str, default: str) -> list[Path]:
    raw = os.environ.get(name, default)
    return [Path(p) for p in raw.split(os.pathsep) if p.strip()]


@dataclass
class Settings:
    data_dir: Path
    fake: bool = False
    host: str = "127.0.0.1"
    port: int = 8090
    # Extra plugin folders read besides /data/plugins (installed) — e.g. /plugins/dev for local, unsigned plugins.
    dev_plugin_dirs: list[Path] = field(default_factory=list)
    # Fake mode: where the fake plugin fetcher looks for plugin sources (folders with a drawbridge.yaml).
    fake_plugin_sources: list[Path] = field(default_factory=list)
    # Fake mode: inventory size and how fast fake phases run (1.0 = a few seconds per phase).
    fake_cards: int = 2
    fake_links: str = "auto"
    fake_speed: float = 1.0
    # Plugin index: a local folder or file:// / https:// URL that holds index.json + index.json.minisig.
    index_url: str = ""
    index_pubkeys: list[Path] = field(default_factory=list)
    drain_timeout_s: float = 60.0
    stop_timeout_s: float = 120.0
    admin_password: str | None = None  # dev convenience only; otherwise one is generated at first start
    log_level: str = "INFO"
    static_dir: Path | None = None

    # ---- derived paths (plan section 2) ----
    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models" / "hf"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def plugins_dir(self) -> Path:
        return self.data_dir / "plugins"

    @property
    def runtimes_dir(self) -> Path:
        return self.data_dir / "runtimes"

    @property
    def index_dir(self) -> Path:
        return self.data_dir / "index"

    @property
    def control_dir(self) -> Path:
        return self.data_dir / "control"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def outputs_dir(self) -> Path:
        return self.data_dir / "outputs"

    @property
    def voices_dir(self) -> Path:
        return self.data_dir / "voices"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "db" / "drawbridge.sqlite"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    def ensure_dirs(self) -> None:
        for p in (
            self.models_dir, self.cache_dir, self.plugins_dir, self.runtimes_dir, self.index_dir,
            self.control_dir, self.backups_dir, self.outputs_dir / "images", self.outputs_dir / "audio",
            self.voices_dir, self.db_path.parent, self.logs_dir, self.secrets_dir,
        ):
            p.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.secrets_dir, 0o700)
        except OSError:  # Windows: no POSIX modes
            pass


def load_settings(**overrides) -> Settings:
    env = os.environ
    s = Settings(
        data_dir=Path(env.get("DRAWBRIDGE_DATA", "/data")),
        fake=_bool("DRAWBRIDGE_FAKE"),
        host=env.get("DRAWBRIDGE_HOST", "127.0.0.1"),
        port=int(env.get("DRAWBRIDGE_PORT", "8090")),
        dev_plugin_dirs=_paths("DRAWBRIDGE_DEV_PLUGINS", "/plugins/dev"),
        fake_plugin_sources=_paths("DRAWBRIDGE_FAKE_PLUGIN_SOURCES", ""),
        fake_cards=int(env.get("DRAWBRIDGE_FAKE_CARDS", "2")),
        fake_links=env.get("DRAWBRIDGE_FAKE_LINKS", "auto"),
        fake_speed=float(env.get("DRAWBRIDGE_FAKE_SPEED", "1.0")),
        index_url=env.get("DRAWBRIDGE_INDEX_URL", ""),
        index_pubkeys=_paths("DRAWBRIDGE_INDEX_PUBKEYS", ""),
        drain_timeout_s=float(env.get("DRAWBRIDGE_DRAIN_TIMEOUT", "60")),
        stop_timeout_s=float(env.get("DRAWBRIDGE_STOP_TIMEOUT", "120")),
        admin_password=env.get("DRAWBRIDGE_ADMIN_PASSWORD") or None,
        log_level=env.get("DRAWBRIDGE_LOG_LEVEL", "INFO"),
        static_dir=Path(env["DRAWBRIDGE_STATIC"]) if env.get("DRAWBRIDGE_STATIC") else None,
    )
    for k, v in overrides.items():
        setattr(s, k, v)
    return s
