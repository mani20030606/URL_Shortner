from functools import cached_property
from math import gcd
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

BASE_DIR = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    """Typed, validated settings loaded from environment variables and .env.

    Real environment variables always win over values in .env.
    """

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["development", "production"] = "development"
    log_level: str = "INFO"

    # Required: no silent SQLite fallback. The app refuses to start without it.
    database_url: str
    redis_url: str = "redis://localhost:6379/0"

    # Public origin used to build short links, e.g. https://sho.rt
    # Required in production; never trust the Host header there.
    public_base_url: str | None = None

    # Redis behaviour
    redis_socket_timeout_seconds: float = 0.2
    redis_circuit_cooldown_seconds: float = 5.0
    cache_ttl_seconds: int = 3600
    cache_ttl_jitter_seconds: int = 300
    negative_cache_ttl_seconds: int = 60
    cache_fill_lock_ms: int = 2000

    # Click buffering
    click_flush_interval_seconds: int = 10
    click_flush_batch_size: int = 100

    # Abuse protection
    rate_limit_shorten_per_minute: int = 30
    admin_api_key: str | None = None
    blocked_hosts: list[str] = Field(default_factory=list)

    # Short code generation (obfuscated, not secret: see app/core/shortener.py)
    code_min_length: int = 7
    # Must be coprime with 62. ~0.618 * 62**7 spreads consecutive IDs widely.
    code_multiplier: int = 2_176_477_521_739

    # Housekeeping: hard-delete links that expired more than N days ago (0 = off)
    expired_retention_days: int = 90
    purge_interval_seconds: int = 3600
    purge_batch_size: int = 1000

    # Database pool (per worker process)
    db_pool_size: int = 10
    db_max_overflow: int = 10

    reserved_aliases: frozenset[str] = frozenset(
        {"health", "shorten", "stats", "urls", "docs", "redoc", "openapi.json", "metrics"}
    )

    @model_validator(mode="after")
    def _validate(self) -> "Settings":
        if gcd(self.code_multiplier, 62) != 1:
            raise ValueError("CODE_MULTIPLIER must be coprime with 62 (odd, not a multiple of 31)")
        if self.public_base_url:
            self.public_base_url = self.public_base_url.rstrip("/")
        if self.app_env == "production":
            if self.database_url.startswith("sqlite"):
                raise ValueError("SQLite is not allowed when APP_ENV=production")
            if not self.public_base_url:
                raise ValueError("PUBLIC_BASE_URL is required when APP_ENV=production")
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @cached_property
    def async_database_url(self) -> str:
        """URL for the app's async engine (asyncpg / aiosqlite)."""
        return _with_driver(self.database_url, async_=True)

    @cached_property
    def sync_database_url(self) -> str:
        """URL for Alembic and other sync tooling (psycopg 3 / pysqlite)."""
        return _with_driver(self.database_url, async_=False)


def _with_driver(raw_url: str, *, async_: bool) -> str:
    """Normalise any postgres/sqlite URL to the driver we actually ship."""
    url = make_url(raw_url)
    backend = url.get_backend_name()
    if backend == "sqlite":
        url = url.set(drivername="sqlite+aiosqlite" if async_ else "sqlite")
    elif backend in ("postgresql", "postgres"):
        if async_:
            url = url.set(drivername="postgresql+asyncpg")
            # asyncpg spells libpq's "sslmode" as "ssl"
            if "sslmode" in url.query:
                query = dict(url.query)
                query["ssl"] = query.pop("sslmode")
                url = url.set(query=query)
        else:
            url = url.set(drivername="postgresql+psycopg")
    return url.render_as_string(hide_password=False)


settings = Settings()
