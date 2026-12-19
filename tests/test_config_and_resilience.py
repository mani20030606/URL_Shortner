import asyncio

import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import Settings, _with_driver
from app.db.redis import breaker
from app.services import cache_service


# ------------------------------------------------------------------- config


def test_database_url_normalised_per_driver():
    raw = "postgresql+psycopg2://u:p@host:5432/db?sslmode=require"
    assert _with_driver(raw, async_=True) == "postgresql+asyncpg://u:p@host:5432/db?ssl=require"
    assert _with_driver(raw, async_=False) == "postgresql+psycopg://u:p@host:5432/db?sslmode=require"
    assert _with_driver("sqlite:///./x.db", async_=True) == "sqlite+aiosqlite:///./x.db"


def test_database_url_is_required(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_production_rejects_sqlite_and_missing_base_url():
    with pytest.raises(ValidationError, match="SQLite"):
        Settings(_env_file=None, app_env="production", database_url="sqlite:///x.db",
                 public_base_url="https://sho.rt")
    with pytest.raises(ValidationError, match="PUBLIC_BASE_URL"):
        Settings(_env_file=None, app_env="production", database_url="postgresql://h/db",
                 public_base_url=None)


def test_code_multiplier_must_be_coprime_with_62():
    with pytest.raises(ValidationError, match="coprime"):
        Settings(_env_file=None, database_url="sqlite:///x.db", code_multiplier=62 * 7)


# ---------------------------------------------------------- circuit breaker


class _BrokenRedis:
    def __init__(self):
        self.calls = 0

    async def get(self, _key):
        self.calls += 1
        raise RedisConnectionError("down")


def test_circuit_breaker_skips_redis_after_failure():
    broken = _BrokenRedis()

    async def scenario():
        assert await cache_service.get_cached_url(broken, "x") is None
        assert breaker.is_open
        # While open, Redis isn't even tried: no extra timeout per request.
        assert await cache_service.get_cached_url(broken, "x") is None
        return broken.calls

    assert asyncio.run(scenario()) == 1
    breaker.reset()
    assert asyncio.run(cache_service.get_cached_url(broken, "x")) is None
    assert broken.calls == 2
