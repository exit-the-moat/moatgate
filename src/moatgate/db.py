"""SQLite store with forward-only migrations.

The plan names SQLModel/SQLAlchemy + Alembic (section 8). v1 uses the stdlib ``sqlite3`` with numbered SQL
migrations in this file instead (DECISIONS.md D-03): one process, one writer, a handful of tables. Migrations are
forward-only, which is why the updater takes a backup first (plan section 7b, step 4).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

MIGRATIONS: list[str] = [
    # 1: core tables
    """
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE admin (id INTEGER PRIMARY KEY CHECK (id = 1), password_hash TEXT NOT NULL, created REAL NOT NULL);
    CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, principal TEXT NOT NULL, created REAL NOT NULL,
                           expires REAL NOT NULL);
    CREATE TABLE api_keys (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, secret_hash TEXT NOT NULL, owner TEXT NOT NULL,
        scopes TEXT NOT NULL, claude_aliases TEXT NOT NULL, rate_limit_rpm INTEGER, expires REAL,
        created REAL NOT NULL, last_used REAL, revoked REAL);
    CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL,
                         principal TEXT, detail TEXT NOT NULL);
    CREATE TABLE plans (id TEXT PRIMARY KEY, name TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL,
                        updated REAL NOT NULL);
    CREATE TABLE model_registry (name TEXT PRIMARY KEY, plugin_id TEXT NOT NULL, created REAL NOT NULL);
    CREATE TABLE model_settings (name TEXT PRIMARY KEY, body TEXT NOT NULL);
    CREATE TABLE downloads (key TEXT PRIMARY KEY, repo TEXT NOT NULL, revision TEXT NOT NULL, state TEXT NOT NULL,
                            progress REAL NOT NULL, bytes_total INTEGER, error TEXT, updated REAL NOT NULL);
    CREATE TABLE licence_acceptances (id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL,
                            revision TEXT NOT NULL, licence TEXT NOT NULL, principal TEXT NOT NULL, ts REAL NOT NULL);
    CREATE TABLE load_history (cache_key TEXT NOT NULL, instance TEXT NOT NULL, seconds REAL NOT NULL,
                               cold INTEGER NOT NULL, ts REAL NOT NULL);
    CREATE TABLE plugin_installs (id TEXT NOT NULL, version TEXT NOT NULL, source TEXT NOT NULL, trust TEXT NOT NULL,
                               commit_sha TEXT, tree_sha256 TEXT, installed REAL NOT NULL, approved_by TEXT,
                               PRIMARY KEY (id, version));
    CREATE TABLE plugin_active (id TEXT PRIMARY KEY, version TEXT NOT NULL);
    CREATE TABLE switches (id TEXT PRIMARY KEY, body TEXT NOT NULL, created REAL NOT NULL);
    """,
    # 2: async jobs (video & music generation)
    """
    CREATE TABLE jobs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        model TEXT NOT NULL,
        plugin_id TEXT NOT NULL,
        status TEXT NOT NULL,
        progress REAL NOT NULL DEFAULT 0.0,
        detail TEXT NOT NULL DEFAULT '',
        request_json TEXT NOT NULL,
        result_json TEXT,
        error TEXT,
        principal TEXT,
        created REAL NOT NULL,
        updated REAL NOT NULL,
        finished REAL
    );
    CREATE INDEX idx_jobs_kind_created ON jobs(kind, created DESC);
    """,
    # 3: telemetry history, outputs gallery, conversations, multi-user accounts, licence notices, builds
    """
    CREATE TABLE telemetry_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        card INTEGER NOT NULL,
        temp_c REAL,
        power_w REAL,
        ddr_used_gb REAL,
        ddr_total_gb REAL,
        aiclk_mhz INTEGER,
        instance_id TEXT,
        state TEXT
    );
    CREATE INDEX idx_telemetry_ts_card ON telemetry_history(ts DESC, card);

    CREATE TABLE outputs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        model TEXT NOT NULL,
        prompt TEXT NOT NULL DEFAULT '',
        path TEXT NOT NULL,
        poster_path TEXT,
        mime TEXT NOT NULL,
        size_bytes INTEGER NOT NULL DEFAULT 0,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        pinned INTEGER NOT NULL DEFAULT 0,
        principal TEXT,
        created REAL NOT NULL
    );
    CREATE INDEX idx_outputs_kind_created ON outputs(kind, created DESC);

    CREATE TABLE conversations (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        model TEXT NOT NULL DEFAULT '',
        system_prompt TEXT NOT NULL DEFAULT '',
        messages_json TEXT NOT NULL DEFAULT '[]',
        principal TEXT,
        created REAL NOT NULL,
        updated REAL NOT NULL
    );
    CREATE INDEX idx_conversations_updated ON conversations(updated DESC);

    CREATE TABLE users (
        username TEXT PRIMARY KEY,
        role TEXT NOT NULL DEFAULT 'user',
        pw_hash TEXT NOT NULL,
        email TEXT NOT NULL DEFAULT '',
        disabled INTEGER NOT NULL DEFAULT 0,
        created REAL NOT NULL,
        last_seen REAL
    );

    CREATE TABLE licence_notices (
        plugin_id TEXT PRIMARY KEY,
        version TEXT NOT NULL DEFAULT '',
        licence_name TEXT NOT NULL DEFAULT '',
        hosted_service TEXT NOT NULL DEFAULT 'unknown',
        osi INTEGER NOT NULL DEFAULT 0,
        attribution INTEGER NOT NULL DEFAULT 0,
        ai_disclosure INTEGER NOT NULL DEFAULT 0,
        only_me INTEGER NOT NULL DEFAULT 1,
        operator_terms_accepted INTEGER NOT NULL DEFAULT 0,
        notice_path TEXT NOT NULL DEFAULT '',
        reviewed_by TEXT,
        reviewed_at REAL
    );

    CREATE TABLE builds (
        id TEXT PRIMARY KEY,
        plugin_id TEXT NOT NULL,
        version TEXT NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        log_path TEXT NOT NULL,
        started REAL NOT NULL,
        finished REAL,
        error TEXT
    );
    CREATE INDEX idx_builds_plugin_started ON builds(plugin_id, started DESC);
    """,
    # 4: per-user TOTP 2FA secret, recovery code hashes, replay protection step
    """
    ALTER TABLE users ADD COLUMN totp_secret TEXT;
    ALTER TABLE users ADD COLUMN totp_enabled INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN totp_recovery_hashes TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE users ADD COLUMN totp_last_step INTEGER;
    """,
    # 5: strip legacy default allowed_for="local" from model_settings unless explicitly opted in
    """
    UPDATE model_settings
    SET body = json_remove(body, '$.allowed_for')
    WHERE json_valid(body)
      AND json_extract(body, '$.allowed_for') = 'local'
      AND COALESCE(json_extract(body, '$.allowed_for_explicit'), 0) != 1;
    """,
]


class DB:
    """A single shared connection guarded by a lock (the control plane is one process, one uvicorn worker)."""

    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    # ---- migrations ----
    def schema_version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    def migrate(self) -> None:
        with self._lock:
            v = self.schema_version()
            for i, sql in enumerate(MIGRATIONS[v:], start=v + 1):
                self.conn.executescript("BEGIN;" + sql + f"; PRAGMA user_version = {i}; COMMIT;")

    # ---- helpers ----
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, tuple(params))

    def one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, tuple(params)).fetchone()

    def all(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, tuple(params)).fetchall()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        r = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return r["value"] if r else default

    def set_meta(self, key: str, value: str) -> None:
        self.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, value))

    def event(self, kind: str, detail: dict, principal: str | None = None) -> None:
        """Structured event/audit log (switches, resets, failures, downloads, key changes)."""
        self.execute("INSERT INTO events(ts,kind,principal,detail) VALUES(?,?,?,?)",
                     (time.time(), kind, principal, json.dumps(detail)))

    def backup_to(self, target: Path) -> None:
        """SQLite online backup (plan section 7b, step 4)."""
        target.parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(str(target))
        with self._lock:
            self.conn.backup(dst)
        dst.close()

    def close(self) -> None:
        with self._lock:
            self.conn.close()
