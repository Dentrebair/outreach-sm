"""PostgreSQL access: connection pool, transactions and a minimal migration runner."""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from dentrebair.config import ROOT

MIGRATIONS_DIR = ROOT / "migrations"


class Database:
    def __init__(self, url: str, min_size: int = 1, max_size: int = 10):
        self.url = url
        self.pool = ConnectionPool(
            url, min_size=min_size, max_size=max_size, kwargs={"row_factory": dict_row}, open=True
        )

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def tx(self) -> Iterator[psycopg.Connection]:
        """A connection inside one transaction. Commits on success, rolls back on error."""
        with self.pool.connection() as conn:
            with conn.transaction():
                yield conn

    # Convenience helpers -------------------------------------------------
    def one(self, sql: str, params: Any = None) -> dict | None:
        with self.tx() as c:
            return c.execute(sql, params).fetchone()

    def all(self, sql: str, params: Any = None) -> list[dict]:
        with self.tx() as c:
            return c.execute(sql, params).fetchall()

    def run(self, sql: str, params: Any = None) -> int:
        with self.tx() as c:
            return c.execute(sql, params).rowcount

    # Migrations ------------------------------------------------------------
    def migrate(self, directory: Path = MIGRATIONS_DIR) -> list[str]:
        applied: list[str] = []
        with self.tx() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
            )
            c.execute("SELECT pg_advisory_xact_lock(424242)")
            done = {r["name"] for r in c.execute("SELECT name FROM schema_migrations").fetchall()}
            for path in sorted(directory.glob("*.sql")):
                if path.name in done:
                    continue
                c.execute(path.read_text(encoding="utf-8"))
                c.execute("INSERT INTO schema_migrations(name) VALUES (%s)", (path.name,))
                applied.append(path.name)
        return applied


def J(value: Any) -> Jsonb:
    """Wrap a Python value (or Pydantic model) for a jsonb parameter."""
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    elif isinstance(value, list) and value and hasattr(value[0], "model_dump"):
        value = [v.model_dump(mode="json") for v in value]
    return Jsonb(json.loads(json.dumps(value, default=str)))


_db: Database | None = None


def get_db() -> Database:
    global _db
    if _db is None:
        from dentrebair.config import get_settings

        _db = Database(get_settings().database_url)
    return _db


def set_db(db: Database | None) -> None:
    global _db
    _db = db
