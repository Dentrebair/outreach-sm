from __future__ import annotations

import os

import pytest

from dentrebair.config import PolicyConfig, Settings
from dentrebair.persistence.db import Database
from dentrebair.telemetry.tracing import init_tracing

TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql://localhost/dentrebair_test")


def _guard_test_database(url: str) -> None:
    """The suite drops and recreates the public schema: never let it touch a non-test database."""
    from urllib.parse import urlparse
    name = urlparse(url).path.lstrip("/")
    if "test" not in name:
        raise pytest.UsageError(f"TEST_DATABASE_URL must name a dedicated test database (got '{name}')")
    runtime_url = os.environ.get("DATABASE_URL")
    if runtime_url and urlparse(runtime_url).path.lstrip("/") == name:
        raise pytest.UsageError("TEST_DATABASE_URL must differ from DATABASE_URL")


@pytest.fixture(scope="session")
def database():
    _guard_test_database(TEST_DB)
    db = Database(TEST_DB, max_size=6)
    with db.tx() as c:
        c.execute("DROP SCHEMA IF EXISTS public CASCADE")
        c.execute("CREATE SCHEMA public")
    db.migrate()
    init_tracing("dentrebair-test", "dentrebair-test", endpoint=None)
    yield db
    db.close()


@pytest.fixture
def db(database):
    tables = [r["tablename"] for r in database.all("SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename<>'schema_migrations'")]
    database.run("TRUNCATE " + ", ".join(tables) + " RESTART IDENTITY CASCADE")
    return database


@pytest.fixture(autouse=True)
def _images_optional(request, monkeypatch):
    """D-058 makes a reviewed image a condition of approval. Tests written before images approve drafts without one,
    so images are optional here unless a test is marked `images_required` (the image tests are)."""
    if request.node.get_closest_marker("images_required"):
        yield
        return
    from dentrebair import config as config_module
    original = PolicyConfig.load.__func__

    def load(cls, path=config_module.CONFIG_PATH):
        p = original(cls, path)
        images = (((p._data.get("engine") or {}).get("outreach") or {}).get("images"))
        if isinstance(images, dict):
            images["required"] = False
        return p
    monkeypatch.setattr(PolicyConfig, "load", classmethod(load))
    config_module.get_policy.cache_clear()
    yield
    config_module.get_policy.cache_clear()


@pytest.fixture
def policy():
    return PolicyConfig.load()


def make_settings(**overrides) -> Settings:
    base = dict(database_url=TEST_DB, outreach_mode="APPROVAL_REQUIRED", live_sending_enabled=False, sender_postal_address="1 Test Street, Bengaluru",
                sender_company_name="Dentrebair", search_provider="fixture", enrichment_provider="mock", openrouter_api_key=None)
    base.update(overrides)
    return Settings(_env_file=None, **base)


@pytest.fixture
def settings():
    return make_settings()
