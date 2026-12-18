"""Configuration from environment variables.

Everything with state lives under ``MOATGATE_DATA`` (plan section 2, storage layout). The defaults are the
container paths; for local development point ``MOATGATE_DATA`` at a folder in the checkout (``.data/``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


# Public pointers. moatgate.app is only a pointer (redirects); trust comes from the minisign signature, so a
# mirror can't change what is accepted. Tried in order; the first index that downloads AND verifies wins.
DEFAULT_INDEX_URLS = (
    "https://index.moatgate.app",
    "https://raw.githubusercontent.com/exit-the-moat/moatgate-index/main",
)
DEFAULT_LINKS = {
    "home": "https://moatgate.app",
    "docs": "https://docs.moatgate.app",
    "source": "https://github.com/exit-the-moat/moatgate",
    "index": "https://index.moatgate.app",
}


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
    # Fake mode: where the fake plugin fetcher looks for plugin sources (folders with a moatgate.yaml).
    fake_plugin_sources: list[Path] = field(default_factory=list)
    # Fake mode: inventory size and how fast fake phases run (1.0 = a few seconds per phase).
    fake_cards: int = 2
    fake_links: str = "auto"
    fake_speed: float = 1.0
    # Real mode: optional Ethernet/QSFP link topology override when tt-smi -s omits links (e.g. ring, pair, 0-1,1-2).
    card_links: str = ""
    # Plugin index (and the release list the updater reads from it): one or more local folders or file:// /
    # https:// URLs holding index.json + index.json.minisig, comma-separated, tried in order. Empty = the defaults.
    index_url: str = ""
    links: dict = field(default_factory=lambda: dict(DEFAULT_LINKS))
    index_pubkeys: list[Path] = field(default_factory=list)
    drain_timeout_s: float = 60.0
    stop_timeout_s: float = 120.0
    admin_password: str | None = None  # dev convenience only; otherwise one is generated at first start
    log_level: str = "INFO"
    static_dir: Path | None = None
    metrics_public: bool = False
    trusted_proxies: str = "127.0.0.1"
    cookie_secure: str = "auto"  # auto | true | false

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
        return self.data_dir / "db" / "moatgate.sqlite"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    @property
    def licences_dir(self) -> Path:
        return self.data_dir / "licences"

    @property
    def index_urls(self) -> list[str]:
        urls = [u.strip() for u in self.index_url.split(",") if u.strip()]
        return urls or list(DEFAULT_INDEX_URLS)

    def ensure_dirs(self) -> None:
        for p in (
            self.models_dir, self.cache_dir, self.plugins_dir, self.runtimes_dir, self.index_dir,
            self.control_dir, self.backups_dir, self.outputs_dir / "images", self.outputs_dir / "audio",
            self.outputs_dir / "video", self.voices_dir, self.db_path.parent, self.logs_dir,
            self.logs_dir / "builds", self.secrets_dir, self.licences_dir,
        ):
            p.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.secrets_dir, 0o700)
        except OSError:  # Windows: no POSIX modes
            pass


def load_settings(**overrides) -> Settings:
    env = os.environ
    s = Settings(
        data_dir=Path(env.get("MOATGATE_DATA", "/data")),
        fake=_bool("MOATGATE_FAKE"),
        host=env.get("MOATGATE_HOST", "127.0.0.1"),
        port=int(env.get("MOATGATE_PORT", "8090")),
        dev_plugin_dirs=_paths("MOATGATE_DEV_PLUGINS", "/plugins/dev"),
        fake_plugin_sources=_paths("MOATGATE_FAKE_PLUGIN_SOURCES", ""),
        fake_cards=int(env.get("MOATGATE_FAKE_CARDS", "2")),
        fake_links=env.get("MOATGATE_FAKE_LINKS", "auto"),
        fake_speed=float(env.get("MOATGATE_FAKE_SPEED", "1.0")),
        card_links=env.get("MOATGATE_CARD_LINKS", "").strip(),
        index_url=env.get("MOATGATE_INDEX_URL", ""),
        index_pubkeys=_paths("MOATGATE_INDEX_PUBKEYS", ""),
        drain_timeout_s=float(env.get("MOATGATE_DRAIN_TIMEOUT", "60")),
        stop_timeout_s=float(env.get("MOATGATE_STOP_TIMEOUT", "120")),
        admin_password=env.get("MOATGATE_ADMIN_PASSWORD") or None,
        log_level=env.get("MOATGATE_LOG_LEVEL", "INFO"),
        static_dir=Path(env["MOATGATE_STATIC"]) if env.get("MOATGATE_STATIC") else None,
        metrics_public=_bool("MOATGATE_METRICS_PUBLIC", False),
        trusted_proxies=env.get("MOATGATE_TRUSTED_PROXIES", "127.0.0.1").strip() or "127.0.0.1",
        cookie_secure=env.get("MOATGATE_COOKIE_SECURE", "auto").strip().lower() or "auto",
    )
    for k in DEFAULT_LINKS:  # MOATGATE_LINK_HOME, MOATGATE_LINK_DOCS, ...
        if env.get(f"MOATGATE_LINK_{k.upper()}"):
            s.links[k] = env[f"MOATGATE_LINK_{k.upper()}"]
    for k, v in overrides.items():
        setattr(s, k, v)
    return s
