import asyncio

import fakeredis.aioredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base, get_db
from app.db.redis import get_redis
from app.main import app
from app.models.url import URL  # noqa: F401 - registers URL table on Base.metadata


@pytest.fixture()
def testing_session_factory(tmp_path):
    test_db_url = f"sqlite:///{tmp_path / 'test.db'}"
    test_engine = create_engine(
        test_db_url,
        connect_args={"check_same_thread": False},
    )
    TestingSessionLocal = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine
    )

    Base.metadata.create_all(bind=test_engine)
    yield TestingSessionLocal
    test_engine.dispose()


@pytest.fixture()
def db_session(testing_session_factory):
    with testing_session_factory() as db:
        yield db


@pytest.fixture()
def fake_redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    asyncio.run(client.aclose())


@pytest.fixture()
def client(testing_session_factory, fake_redis, monkeypatch):
    def override_get_db():
        db = testing_session_factory()
        try:
            yield db
        finally:
            db.close()

    async def fake_init_redis():
        return fake_redis

    async def fake_close_redis():
        return None

    # Keep lifespan isolated from live Supabase / external Redis during tests
    monkeypatch.setattr("app.main.SessionLocal", testing_session_factory)
    monkeypatch.setattr("app.main.init_redis", fake_init_redis)
    monkeypatch.setattr("app.main.close_redis", fake_close_redis)
    monkeypatch.setattr("app.main.get_redis", lambda: fake_redis)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = lambda: fake_redis

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()
