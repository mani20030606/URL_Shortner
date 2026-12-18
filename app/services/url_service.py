import logging
import math
from datetime import datetime, timedelta, timezone

import redis.asyncio as redis
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import (
    AliasAlreadyExistsError,
    ReservedAliasError,
    URLExpiredError,
    URLNotFoundError,
)
from app.core.shortener import encode_base62
from app.models.url import URL
from app.schemas.url import URLStatsResponse
from app.services.cache_service import (
    EXPIRED_SENTINEL,
    MISSING_SENTINEL,
    get_cached_url,
    get_pending_clicks,
    invalidate_as_missing,
    pop_pending_click_deltas,
    record_click,
    restore_pending_click_deltas,
    set_cached_url,
)

logger = logging.getLogger(__name__)


def _normalize_utc(dt: datetime | None) -> datetime | None:
    """Ensure datetimes read from SQLite or Postgres are timezone-aware UTC."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _remaining_ttl_seconds(expires_at: datetime | None, now: datetime) -> int | None:
    """Return remaining lifetime in seconds, None if permanent, or 0 if expired."""
    normalized = _normalize_utc(expires_at)
    if normalized is None:
        return None
    if normalized <= now:
        return 0
    return max(1, math.floor((normalized - now).total_seconds()))


def _increment_clicks_in_db(db: Session, short_code: str, now: datetime) -> None:
    """Fallback direct SQL click increment when Redis is unavailable."""
    db.execute(
        update(URL)
        .where(URL.short_code == short_code, URL.deleted_at.is_(None))
        .values(clicks=URL.clicks + 1, last_accessed_at=now)
    )
    db.commit()


def _generate_unique_code(db: Session, row_id: int) -> str:
    """Generate a Base62 code that skips reserved words and existing aliases."""
    candidate = row_id + settings.id_offset
    short_code = encode_base62(candidate)
    while (
        short_code.lower() in settings.reserved_aliases
        or db.scalar(select(URL.id).where(URL.short_code == short_code)) is not None
    ):
        candidate += 1
        short_code = encode_base62(candidate)
    return short_code


def create_short_url(
    db: Session,
    original_url: str,
    custom_alias: str | None = None,
    expires_in_seconds: int | None = None,
) -> URL:
    """Create and persist a shortened URL, optionally with a custom alias and TTL."""
    expires_at = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds)
        if expires_in_seconds is not None
        else None
    )

    if custom_alias is not None:
        if custom_alias.lower() in settings.reserved_aliases:
            raise ReservedAliasError(f"Alias '{custom_alias}' is reserved")

        url_obj = URL(
            original_url=original_url,
            short_code=custom_alias,
            expires_at=expires_at,
        )
        db.add(url_obj)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise AliasAlreadyExistsError(
                f"Alias '{custom_alias}' is already in use"
            ) from exc
        db.refresh(url_obj)
        return url_obj

    url_obj = URL(original_url=original_url, expires_at=expires_at)
    db.add(url_obj)
    db.flush()  # Assigns auto-incremented id before encoding short_code

    url_obj.short_code = _generate_unique_code(db, url_obj.id)
    db.commit()
    db.refresh(url_obj)
    return url_obj


async def resolve_and_track_url(
    db: Session,
    cache: redis.Redis | None,
    short_code: str,
) -> str:
    """Resolve short_code via Redis cache-aside (fallback to DB) and record click."""
    now = datetime.now(timezone.utc)

    cached = await get_cached_url(cache, short_code)
    if cached == MISSING_SENTINEL:
        raise URLNotFoundError(f"Short URL '{short_code}' not found")
    if cached == EXPIRED_SENTINEL:
        raise URLExpiredError(f"Short URL '{short_code}' has expired")
    if cached is not None:
        if not await record_click(cache, short_code):
            _increment_clicks_in_db(db, short_code, now)
        return cached

    url_obj = db.scalar(
        select(URL).where(URL.short_code == short_code, URL.deleted_at.is_(None))
    )
    if url_obj is None:
        await set_cached_url(
            cache,
            short_code,
            MISSING_SENTINEL,
            ttl_seconds=settings.negative_cache_ttl_seconds,
        )
        raise URLNotFoundError(f"Short URL '{short_code}' not found")

    ttl = _remaining_ttl_seconds(url_obj.expires_at, now)
    if ttl == 0:
        await set_cached_url(
            cache,
            short_code,
            EXPIRED_SENTINEL,
            ttl_seconds=settings.negative_cache_ttl_seconds,
        )
        raise URLExpiredError(f"Short URL '{short_code}' has expired")

    # Permanent links (ttl=None) are stored without EX so allkeys-lfu manages eviction
    await set_cached_url(cache, short_code, url_obj.original_url, ttl_seconds=ttl)
    if not await record_click(cache, short_code):
        _increment_clicks_in_db(db, short_code, now)
    return url_obj.original_url


async def get_url_stats(
    db: Session,
    cache: redis.Redis | None,
    short_code: str,
) -> URLStatsResponse:
    """Return combined DB + unflushed Redis click analytics for an active short URL."""
    url_obj = db.scalar(
        select(URL).where(URL.short_code == short_code, URL.deleted_at.is_(None))
    )
    if url_obj is None:
        raise URLNotFoundError(f"Short URL '{short_code}' not found")

    pending = await get_pending_clicks(cache, short_code)
    return URLStatsResponse(
        short_code=url_obj.short_code,
        original_url=url_obj.original_url,
        clicks=url_obj.clicks + pending,
        created_at=url_obj.created_at,
        last_accessed_at=url_obj.last_accessed_at,
        expires_at=url_obj.expires_at,
    )


async def delete_short_url(
    db: Session,
    cache: redis.Redis | None,
    short_code: str,
) -> None:
    """Soft-delete in primary DB first, then immediately block in Redis cache."""
    url_obj = db.scalar(
        select(URL).where(URL.short_code == short_code, URL.deleted_at.is_(None))
    )
    if url_obj is None:
        raise URLNotFoundError(f"Short URL '{short_code}' not found")

    url_obj.deleted_at = datetime.now(timezone.utc)
    db.commit()

    await invalidate_as_missing(cache, short_code)


async def flush_pending_clicks(db: Session, cache: redis.Redis | None) -> int:
    """Flush buffered Redis click counts into the SQL database in batches."""
    if cache is None:
        return 0

    total_flushed = 0
    while deltas := await pop_pending_click_deltas(
        cache, settings.click_flush_batch_size
    ):
        now = datetime.now(timezone.utc)
        try:
            for short_code, delta in deltas.items():
                db.execute(
                    update(URL)
                    .where(URL.short_code == short_code, URL.deleted_at.is_(None))
                    .values(clicks=URL.clicks + delta, last_accessed_at=now)
                )
            db.commit()
            total_flushed += sum(deltas.values())
        except Exception as exc:
            db.rollback()
            logger.exception("Click flush DB error (%s); restoring counts to Redis", exc)
            await restore_pending_click_deltas(cache, deltas)
            break
    return total_flushed