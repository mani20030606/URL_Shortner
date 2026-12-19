import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import redis.asyncio as redis
from sqlalchemy import bindparam, delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    AliasAlreadyExistsError,
    AuthenticationRequiredError,
    InvalidTargetURLError,
    PermissionDeniedError,
    ReservedAliasError,
    URLExpiredError,
    URLNotFoundError,
)
from app.core.metrics import CACHE_LOOKUPS, CLICKS_FLUSHED, REDIRECTS
from app.core.security import api_key_matches, hash_token, new_management_token, token_matches
from app.core.shortener import candidate_codes
from app.models.url import URL
from app.schemas.url import URLStatsResponse
from app.services import local_clicks
from app.services.cache_service import (
    EXPIRED_SENTINEL,
    MISSING_SENTINEL,
    acquire_fill_lock,
    clear_cached_url,
    get_cached_url,
    get_pending_clicks,
    invalidate_as_missing,
    is_available,
    pop_pending_click_deltas,
    positive_cache_ttl,
    record_click,
    release_fill_lock,
    restore_pending_click_deltas,
    set_cached_url,
)

logger = logging.getLogger(__name__)

CREATE_ATTEMPTS = 3
FILL_WAIT_STEPS = 5
FILL_WAIT_SECONDS = 0.02


@dataclass(frozen=True)
class CreatedURL:
    url: URL
    management_token: str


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


def _host_matches(host: str, blocked: str) -> bool:
    blocked = blocked.lower().lstrip(".")
    return host == blocked or host.endswith("." + blocked)


def validate_target_url(original_url: str, service_base_url: str) -> None:
    """Reject links back to this service (redirect loops) and blocked hosts."""
    host = (urlsplit(original_url).hostname or "").lower()
    own_host = (urlsplit(service_base_url).hostname or "").lower()
    if own_host and host == own_host:
        raise InvalidTargetURLError("Cannot shorten a link that points to this service")
    for blocked in settings.blocked_hosts:
        if _host_matches(host, blocked):
            raise InvalidTargetURLError(f"Links to '{host}' are not allowed")


async def _code_is_taken(db: AsyncSession, code: str) -> bool:
    return (await db.scalar(select(URL.id).where(URL.short_code == code))) is not None


async def create_short_url(
    db: AsyncSession,
    original_url: str,
    *,
    service_base_url: str,
    custom_alias: str | None = None,
    expires_in_seconds: int | None = None,
    cache: redis.Redis | None = None,
) -> CreatedURL:
    """Create a short URL. Returns the row plus a one-time management token."""
    validate_target_url(original_url, service_base_url)

    expires_at = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds)
        if expires_in_seconds is not None
        else None
    )
    token = new_management_token()
    token_hash = hash_token(token)

    if custom_alias is not None:
        if custom_alias.lower() in settings.reserved_aliases:
            raise ReservedAliasError(f"Alias '{custom_alias}' is reserved")

        url_obj = URL(
            original_url=original_url,
            short_code=custom_alias,
            expires_at=expires_at,
            management_token_hash=token_hash,
        )
        db.add(url_obj)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise AliasAlreadyExistsError(f"Alias '{custom_alias}' is already in use") from exc
        await clear_cached_url(cache, custom_alias)
        return CreatedURL(url_obj, token)

    # Generated code: insert to get an ID, derive the code from it. A custom
    # alias can be created concurrently with the same value, so the final
    # commit can still hit the unique index: retry with a fresh row.
    for _ in range(CREATE_ATTEMPTS):
        url_obj = URL(
            original_url=original_url,
            expires_at=expires_at,
            management_token_hash=token_hash,
        )
        db.add(url_obj)
        await db.flush()

        for code in candidate_codes(
            url_obj.id, settings.code_min_length, settings.code_multiplier
        ):
            if code.lower() not in settings.reserved_aliases and not await _code_is_taken(db, code):
                url_obj.short_code = code
                break
        else:
            await db.rollback()
            continue

        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            logger.info("Generated code collided at commit; retrying")
            continue
        await clear_cached_url(cache, url_obj.short_code)
        return CreatedURL(url_obj, token)

    raise RuntimeError("Could not allocate a unique short code")


async def _find_active(db: AsyncSession, short_code: str) -> URL | None:
    return await db.scalar(
        select(URL).where(URL.short_code == short_code, URL.deleted_at.is_(None))
    )


async def _track_click(cache: redis.Redis | None, short_code: str) -> None:
    if not await record_click(cache, short_code):
        local_clicks.add(short_code)


async def _wait_for_fill(cache: redis.Redis | None, short_code: str) -> str | None:
    """Another request is loading this code; give it a moment instead of
    also hitting the database (cache stampede protection)."""
    for _ in range(FILL_WAIT_STEPS):
        await asyncio.sleep(FILL_WAIT_SECONDS)
        cached = await get_cached_url(cache, short_code)
        if cached is not None:
            return cached
    return None


def _cached_outcome(short_code: str, cached: str) -> str:
    if cached == MISSING_SENTINEL:
        CACHE_LOOKUPS.labels("negative_hit").inc()
        REDIRECTS.labels("not_found").inc()
        raise URLNotFoundError(f"Short URL '{short_code}' not found")
    if cached == EXPIRED_SENTINEL:
        CACHE_LOOKUPS.labels("negative_hit").inc()
        REDIRECTS.labels("expired").inc()
        raise URLExpiredError(f"Short URL '{short_code}' has expired")
    return cached


async def resolve_and_track_url(
    db: AsyncSession,
    cache: redis.Redis | None,
    short_code: str,
) -> str:
    """Resolve short_code via Redis cache-aside (fallback to DB) and record a click."""
    cached = await get_cached_url(cache, short_code)
    if cached is not None:
        target = _cached_outcome(short_code, cached)
        CACHE_LOOKUPS.labels("hit").inc()
        await _track_click(cache, short_code)
        REDIRECTS.labels("ok").inc()
        return target

    CACHE_LOOKUPS.labels("miss" if is_available(cache) else "bypass").inc()

    lock = await acquire_fill_lock(cache, short_code)
    if lock is False:
        cached = await _wait_for_fill(cache, short_code)
        if cached is not None:
            target = _cached_outcome(short_code, cached)
            await _track_click(cache, short_code)
            REDIRECTS.labels("ok").inc()
            return target

    try:
        return await _load_from_db(db, cache, short_code)
    finally:
        if lock:
            await release_fill_lock(cache, short_code)


async def _load_from_db(
    db: AsyncSession, cache: redis.Redis | None, short_code: str
) -> str:
    now = datetime.now(timezone.utc)
    url_obj = await _find_active(db, short_code)
    if url_obj is None:
        await set_cached_url(
            cache,
            short_code,
            MISSING_SENTINEL,
            settings.negative_cache_ttl_seconds,
            only_if_absent=True,
        )
        REDIRECTS.labels("not_found").inc()
        raise URLNotFoundError(f"Short URL '{short_code}' not found")

    remaining = _remaining_ttl_seconds(url_obj.expires_at, now)
    if remaining == 0:
        await set_cached_url(
            cache,
            short_code,
            EXPIRED_SENTINEL,
            settings.negative_cache_ttl_seconds,
            only_if_absent=True,
        )
        REDIRECTS.labels("expired").inc()
        raise URLExpiredError(f"Short URL '{short_code}' has expired")

    await set_cached_url(
        cache,
        short_code,
        url_obj.original_url,
        positive_cache_ttl(remaining),
        only_if_absent=True,
    )
    await _track_click(cache, short_code)
    REDIRECTS.labels("ok").inc()
    return url_obj.original_url


async def get_url_stats(
    db: AsyncSession,
    cache: redis.Redis | None,
    short_code: str,
) -> URLStatsResponse:
    """DB clicks + clicks still buffered in Redis / this process."""
    url_obj = await _find_active(db, short_code)
    if url_obj is None:
        raise URLNotFoundError(f"Short URL '{short_code}' not found")

    pending = await get_pending_clicks(cache, short_code) + local_clicks.pending(short_code)
    return URLStatsResponse(
        short_code=url_obj.short_code,
        original_url=url_obj.original_url,
        clicks=url_obj.clicks + pending,
        created_at=url_obj.created_at,
        last_accessed_at=url_obj.last_accessed_at,
        expires_at=url_obj.expires_at,
    )


async def delete_short_url(
    db: AsyncSession,
    cache: redis.Redis | None,
    short_code: str,
    *,
    management_token: str | None,
    api_key: str | None,
) -> None:
    """Soft-delete (owner token or admin API key required), then block in Redis."""
    if not management_token and not api_key:
        raise AuthenticationRequiredError(
            "Provide the link's management token (Authorization: Bearer ...) or an admin API key"
        )

    url_obj = await _find_active(db, short_code)
    if url_obj is None:
        raise URLNotFoundError(f"Short URL '{short_code}' not found")

    is_admin = api_key is not None and api_key_matches(api_key, settings.admin_api_key)
    is_owner = management_token is not None and token_matches(
        management_token, url_obj.management_token_hash
    )
    if not (is_admin or is_owner):
        raise PermissionDeniedError("Not allowed to delete this link")

    url_obj.deleted_at = datetime.now(timezone.utc)
    await db.commit()

    local_clicks.discard(short_code)
    await invalidate_as_missing(cache, short_code)


# ------------------------------------------------------------ background jobs

_urls = URL.__table__
_apply_click_delta = (
    update(_urls)
    .where(_urls.c.short_code == bindparam("b_code"), _urls.c.deleted_at.is_(None))
    .values(clicks=_urls.c.clicks + bindparam("b_delta"), last_accessed_at=bindparam("b_now"))
)


async def _write_deltas(db: AsyncSession, deltas: dict[str, int]) -> None:
    """One batched (executemany) UPDATE for a whole set of codes."""
    now = datetime.now(timezone.utc)
    await db.execute(
        _apply_click_delta,
        [{"b_code": code, "b_delta": delta, "b_now": now} for code, delta in deltas.items()],
    )
    await db.commit()


async def flush_pending_clicks(db: AsyncSession, cache: redis.Redis | None) -> int:
    """Flush buffered click counts (local fallback buffer, then Redis) into the DB."""
    total = 0

    local = local_clicks.drain()
    if local:
        try:
            await _write_deltas(db, local)
            total += sum(local.values())
        except Exception:
            await db.rollback()
            logger.exception("Local click flush failed; keeping counts in memory")
            local_clicks.restore(local)
            return total

    while deltas := await pop_pending_click_deltas(cache, settings.click_flush_batch_size):
        try:
            await _write_deltas(db, deltas)
            total += sum(deltas.values())
        except Exception:
            await db.rollback()
            logger.exception("Click flush DB error; restoring counts")
            if not await restore_pending_click_deltas(cache, deltas):
                local_clicks.restore(deltas)
            break

    CLICKS_FLUSHED.inc(total)
    return total


async def purge_expired_urls(db: AsyncSession) -> int:
    """Hard-delete links that expired more than `expired_retention_days` ago.

    After this their codes can be claimed again as custom aliases, which is
    why there is a retention window rather than deleting at expiry.
    """
    if settings.expired_retention_days <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.expired_retention_days)
    removed = 0
    while True:
        batch = (
            select(URL.id)
            .where(URL.expires_at.is_not(None), URL.expires_at < cutoff)
            .limit(settings.purge_batch_size)
        )
        result = await db.execute(
            delete(URL).where(URL.id.in_(batch)).execution_options(synchronize_session=False)
        )
        await db.commit()
        removed += result.rowcount or 0
        if (result.rowcount or 0) < settings.purge_batch_size:
            return removed
