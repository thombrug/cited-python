"""Local SQLite registry for installed agents and API keys.

Stores metadata about agents installed via `cited install` and API keys
stored via `cited keys set`, enabling `cited serve` to list and execute
agents without network access.

Database location: ~/.cited-agents/registry.db
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import get_config


SCHEMA_VERSION = 1

# SDK name → environment variable name
SDK_KEY_MAP: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "google": "GOOGLE_API_KEY",
    "mistral": "MISTRAL_API_KEY",
}

# Reverse: env var name → SDK name
KEY_SDK_MAP: dict[str, str] = {v: k for k, v in SDK_KEY_MAP.items()}

_CREATE_TABLES = """\
CREATE TABLE IF NOT EXISTS installed_agents (
    slug            TEXT PRIMARY KEY,
    version         TEXT NOT NULL,
    title           TEXT NOT NULL DEFAULT '',
    description     TEXT NOT NULL DEFAULT '',
    cache_path      TEXT NOT NULL,
    blueprint_json  TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'installed',
    installed_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS api_keys (
    name       TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    sdk        TEXT NOT NULL DEFAULT '',
    added_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);
"""


@dataclass
class InstalledAgent:
    """An agent registered in the local registry."""
    slug: str
    version: str
    title: str
    description: str
    cache_path: str
    blueprint: dict[str, Any]
    status: str
    installed_at: str
    updated_at: str


@dataclass
class StoredKey:
    """An API key stored in the registry (value not exposed in listings)."""
    name: str
    sdk: str
    added_at: str


class Registry:
    """Thread-safe SQLite registry for locally installed agents and API keys."""

    def __init__(self, db_path: Path | None = None) -> None:
        if db_path is None:
            config = get_config()
            config.ensure_dirs()
            db_path = config.registry_path
        self._db_path = db_path
        self._lock = threading.Lock()
        self._conn = self._connect()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_CREATE_TABLES)
            # Set schema version if not present
            cur = self._conn.execute("SELECT version FROM schema_version LIMIT 1")
            if cur.fetchone() is None:
                self._conn.execute(
                    "INSERT INTO schema_version (version) VALUES (?)",
                    (SCHEMA_VERSION,),
                )
            self._conn.commit()

    # ── Agent CRUD ──────────────────────────────────────────────────────────

    def register(
        self,
        slug: str,
        version: str,
        cache_path: Path,
        blueprint: dict[str, Any],
    ) -> InstalledAgent:
        """Register or update an installed agent."""
        title = blueprint.get("title", "")
        description = blueprint.get("description", "")
        bp_json = json.dumps(blueprint)

        with self._lock:
            self._conn.execute(
                """\
                INSERT OR REPLACE INTO installed_agents
                    (slug, version, title, description, cache_path, blueprint_json, status, installed_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'installed', datetime('now'), datetime('now'))
                """,
                (slug, version, title, description, str(cache_path), bp_json),
            )
            self._conn.commit()
            cur = self._conn.execute(
                "SELECT * FROM installed_agents WHERE slug = ?", (slug,)
            )
            return self._row_to_agent(cur.fetchone())

    def unregister(self, slug: str) -> bool:
        """Remove an agent from the registry. Returns True if removed."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM installed_agents WHERE slug = ?", (slug,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def get(self, slug: str) -> InstalledAgent | None:
        """Get an installed agent by slug."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM installed_agents WHERE slug = ?", (slug,)
            )
            row = cur.fetchone()
        if row is None:
            return None
        return self._row_to_agent(row)

    def list_all(self) -> list[InstalledAgent]:
        """List all installed agents."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM installed_agents ORDER BY slug"
            )
            rows = cur.fetchall()
        return [self._row_to_agent(row) for row in rows]

    def update_status(self, slug: str, status: str) -> None:
        """Update an agent's status."""
        with self._lock:
            self._conn.execute(
                "UPDATE installed_agents SET status = ?, updated_at = datetime('now') WHERE slug = ?",
                (status, slug),
            )
            self._conn.commit()

    # ── API Key Management ──────────────────────────────────────────────────

    def set_key(self, name: str, value: str, sdk: str = "") -> None:
        """Store an API key. SDK is auto-detected from name if not provided."""
        if not sdk:
            sdk = KEY_SDK_MAP.get(name, "")
        with self._lock:
            self._conn.execute(
                """\
                INSERT OR REPLACE INTO api_keys (name, value, sdk, added_at)
                VALUES (?, ?, ?, datetime('now'))
                """,
                (name, value, sdk),
            )
            self._conn.commit()

    def get_key(self, name: str) -> str | None:
        """Get an API key value by name."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT value FROM api_keys WHERE name = ?", (name,)
            )
            row = cur.fetchone()
        return row["value"] if row else None

    def remove_key(self, name: str) -> bool:
        """Remove an API key. Returns True if removed."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM api_keys WHERE name = ?", (name,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_keys(self) -> list[StoredKey]:
        """List all stored API keys (without values)."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT name, sdk, added_at FROM api_keys ORDER BY name"
            )
            rows = cur.fetchall()
        return [StoredKey(name=r["name"], sdk=r["sdk"], added_at=r["added_at"]) for r in rows]

    def available_sdks(self) -> list[str]:
        """Return list of SDKs for which API keys are stored."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT DISTINCT sdk FROM api_keys WHERE sdk != '' ORDER BY sdk"
            )
            rows = cur.fetchall()
        return [r["sdk"] for r in rows]

    def get_env_for_agent(self, slug: str) -> dict[str, str]:
        """Get stored env vars needed by an agent. Returns {name: value} for matching keys."""
        agent = self.get(slug)
        if agent is None:
            return {}

        # Get required env vars from blueprint
        runtime = agent.blueprint.get("runtime", {})
        env_vars = runtime.get("env", [])
        required_names = {v["name"] for v in env_vars}

        # Also check spawn_protocol.required_env
        spawn = agent.blueprint.get("spawn_protocol", {})
        for name in spawn.get("required_env", []):
            required_names.add(name)

        if not required_names:
            return {}

        # Fetch stored values for matching keys
        result: dict[str, str] = {}
        for name in required_names:
            value = self.get_key(name)
            if value is not None:
                result[name] = value
        return result

    # ── Helpers ─────────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_agent(row: sqlite3.Row) -> InstalledAgent:
        return InstalledAgent(
            slug=row["slug"],
            version=row["version"],
            title=row["title"],
            description=row["description"],
            cache_path=row["cache_path"],
            blueprint=json.loads(row["blueprint_json"]),
            status=row["status"],
            installed_at=row["installed_at"],
            updated_at=row["updated_at"],
        )

    def close(self) -> None:
        """Close the database connection."""
        self._conn.close()


# ── Module-level singleton ──────────────────────────────────────────────────

_registry: Registry | None = None


def get_registry(db_path: Path | None = None) -> Registry:
    """Get or create the global registry instance."""
    global _registry
    if _registry is None:
        _registry = Registry(db_path)
    return _registry
