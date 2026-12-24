from __future__ import annotations

import os
from collections.abc import AsyncIterator

import httpx
import psycopg
import pytest

from dispatchgrid.api import create_app
from dispatchgrid.config import Settings
from dispatchgrid.service import DispatchService

DB_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get(
    "DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/dispatch_test"
)

TABLES = "events, dispatch_runs, surge_cells, order_rejections, orders, drivers"


def _ensure_db() -> None:
    base, _, name = DB_URL.rpartition("/")
    try:
        with psycopg.connect(DB_URL, connect_timeout=3):
            return
    except psycopg.OperationalError:
        pass
    with psycopg.connect(f"{base}/postgres", autocommit=True, connect_timeout=3) as c:
        c.execute(f'CREATE DATABASE "{name}"')


@pytest.fixture(scope="session")
async def app_client() -> AsyncIterator[tuple[httpx.AsyncClient, DispatchService]]:
    try:
        _ensure_db()
    except psycopg.OperationalError as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"PostgreSQL not reachable at {DB_URL}: {exc}")
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    settings = Settings(database_url=DB_URL, quote_secret=b"test-secret", dispatch_interval_s=0)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, app.state.svc


@pytest.fixture
async def api(app_client: tuple[httpx.AsyncClient, DispatchService]) -> AsyncIterator[httpx.AsyncClient]:
    client, svc = app_client
    async with svc.pool.connection() as conn:
        await conn.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
    original = svc.settings
    yield client
    svc.settings = original


@pytest.fixture
def svc(app_client: tuple[httpx.AsyncClient, DispatchService]) -> DispatchService:
    return app_client[1]
