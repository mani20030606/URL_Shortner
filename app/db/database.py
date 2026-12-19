from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings


class Base(DeclarativeBase):
    pass


def build_engine(url: str) -> AsyncEngine:
    """Create an async engine; DB I/O never blocks the event loop."""
    if url.startswith("sqlite"):
        return create_async_engine(url, connect_args={"check_same_thread": False})

    return create_async_engine(
        url,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=1800,
        # Supabase/PgBouncer in transaction mode can't use prepared statements.
        connect_args={"statement_cache_size": 0},
    )


engine = build_engine(settings.async_database_url)

# expire_on_commit=False: objects stay readable after commit without an
# implicit (and in async, illegal) lazy reload.
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


async def get_db() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as db:
        yield db


async def init_db() -> None:
    """Create tables directly (local scripts only; production uses Alembic)."""
    import app.models.url  # noqa: F401 - registers URL table on Base.metadata

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
