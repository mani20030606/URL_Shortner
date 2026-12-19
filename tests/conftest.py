import asyncio
import os

# Pin settings before the app is imported so a developer's .env (e.g. a real
# Supabase URL) is never used by tests. Real env vars beat .env values.
os.environ["APP_ENV"] = "development"
os.environ["DATABASE_URL"] = "sqlite:///./unused-test.db"
os.environ["REDIS_URL"] = "redis://localhost:6399/0"
os.environ["PUBLIC_BASE_URL"] = "https://sho.rt"
os.environ["ADMIN_API_KEY"] = "test-admin-key"
os.environ["BLOCKED_HOSTS"] = '["blocked.example"]'

import fakeredis.aioredis  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.core.config import _with_driver  # noqa: E402
from app.db.database import Base, get_db  # noqa: E402
from app.db.redis import breaker, get_redis  # noqa: E402
from app.main import app  # noqa: E402
from app.models.url import URL  # noqa: E402,F401 - registers URL table on Base.metadata
from app.services import local_clicks  # noqa: E402


@pytest.fixture()
def database_url(tmp_path):
    """SQLite by default; set TEST_DATABASE_URL to run against real Postgres."""
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{(tmp_path / 'test.db').as_posix()}"


@pytest.fixture()
def sync_engine(database_url):
    engine = create_engine(_with_driver(database_url, async_=False))
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture()
def async_session_factory(database_url, sync_engine):
    # NullPool: connections never outlive the event loop that opened them.
    engine = create_async_engine(_with_driver(database_url, async_=True), poolclass=NullPool)
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@pytest.fixture()
def db_session(sync_engine):
    """Sync session for test assertions/setup (separate from the app's async one)."""
    with sessionmaker(bind=sync_engine)() as db:
        yield db


@pytest.fixture()
def fake_redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    asyncio.run(client.aclose())


@pytest.fixture(autouse=True)
def _reset_global_state():
    breaker.reset()
    local_clicks.drain()
    yield
    breaker.reset()
    local_clicks.drain()


@pytest.fixture()
def client(async_session_factory, fake_redis, monkeypatch):
    async def override_get_db():
        async with async_session_factory() as db:
            yield db

    async def fake_init_redis():
        return fake_redis

    async def fake_close_redis():
        return None

    # Keep lifespan isolated from live Supabase / external Redis during tests
    monkeypatch.setattr("app.main.SessionLocal", async_session_factory)
    monkeypatch.setattr("app.main.init_redis", fake_init_redis)
    monkeypatch.setattr("app.main.close_redis", fake_close_redis)
    monkeypatch.setattr("app.main.get_redis", lambda: fake_redis)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = lambda: fake_redis

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()


@pytest.fixture()
def run_with_db(client, async_session_factory):
    """Run `await fn(db, *args)` on the app's event loop with a fresh session."""

    def _run(fn, *args):
        async def _inner():
            async with async_session_factory() as db:
                return await fn(db, *args)

        return client.portal.call(_inner)

    return _run
