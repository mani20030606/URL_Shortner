import logging

import redis.asyncio as redis
from redis.exceptions import RedisError

from app.core.config import settings

logger = logging.getLogger(__name__)

MISSING_SENTINEL = "__MISSING__"
EXPIRED_SENTINEL = "__EXPIRED__"
DIRTY_CLICKS_SET = "dirty_clicks"


def url_cache_key(short_code: str) -> str:
    return f"url:{short_code}"


def clicks_cache_key(short_code: str) -> str:
    return f"clicks:{short_code}"


async def get_cached_url(cache: redis.Redis | None, short_code: str) -> str | None:
    """Read cached target URL or sentinel from Redis; return None on miss or error."""
    if cache is None:
        return None
    try:
        return await cache.get(url_cache_key(short_code))
    except RedisError as exc:
        logger.warning("Redis GET failed for %s: %s", short_code, exc)
        return None


async def set_cached_url(
    cache: redis.Redis | None,
    short_code: str,
    value: str,
    ttl_seconds: int | None = None,
) -> None:
    """Cache a URL (no TTL for permanent links so allkeys-lfu manages eviction)."""
    if cache is None:
        return
    try:
        key = url_cache_key(short_code)
        if ttl_seconds is None:
            await cache.set(key, value)
        else:
            await cache.set(key, value, ex=ttl_seconds)
    except RedisError as exc:
        logger.warning("Redis SET failed for %s: %s", short_code, exc)


async def invalidate_as_missing(cache: redis.Redis | None, short_code: str) -> None:
    """Block deleted links in Redis briefly and clear pending click buffers."""
    if cache is None:
        return
    try:
        async with cache.pipeline(transaction=False) as pipe:
            pipe.set(
                url_cache_key(short_code),
                MISSING_SENTINEL,
                ex=settings.negative_cache_ttl_seconds,
            )
            pipe.delete(clicks_cache_key(short_code))
            pipe.srem(DIRTY_CLICKS_SET, short_code)
            await pipe.execute()
    except RedisError as exc:
        logger.warning("Redis invalidation failed for %s: %s", short_code, exc)


async def record_click(cache: redis.Redis | None, short_code: str) -> bool:
    """Atomically increment click buffer in Redis; return False if Redis failed."""
    if cache is None:
        return False
    try:
        async with cache.pipeline(transaction=False) as pipe:
            pipe.incr(clicks_cache_key(short_code))
            pipe.sadd(DIRTY_CLICKS_SET, short_code)
            await pipe.execute()
        return True
    except RedisError as exc:
        logger.warning("Redis click tracking failed for %s: %s", short_code, exc)
        return False


async def get_pending_clicks(cache: redis.Redis | None, short_code: str) -> int:
    """Return buffered click count waiting in Redis for the next DB flush."""
    if cache is None:
        return 0
    try:
        raw = await cache.get(clicks_cache_key(short_code))
        return int(raw) if raw is not None else 0
    except (RedisError, ValueError) as exc:
        logger.warning("Redis pending clicks read failed for %s: %s", short_code, exc)
        return 0


async def pop_pending_click_deltas(
    cache: redis.Redis | None,
    batch_size: int,
) -> dict[str, int]:
    """Atomically drain a batch of pending click counters from Redis."""
    if cache is None:
        return {}
    try:
        codes = await cache.spop(DIRTY_CLICKS_SET, batch_size)
        if not codes:
            return {}
        if isinstance(codes, str):
            codes = [codes]

        async with cache.pipeline(transaction=False) as pipe:
            for code in codes:
                pipe.getdel(clicks_cache_key(code))
            values = await pipe.execute()

        deltas: dict[str, int] = {}
        for code, raw in zip(codes, values):
            if raw is not None:
                count = int(raw)
                if count > 0:
                    deltas[code] = count
        return deltas
    except (RedisError, ValueError) as exc:
        logger.warning("Redis click drain failed: %s", exc)
        return {}


async def restore_pending_click_deltas(
    cache: redis.Redis | None,
    deltas: dict[str, int],
) -> None:
    """Re-queue pending click counts into Redis if a DB flush fails."""
    if cache is None or not deltas:
        return
    try:
        async with cache.pipeline(transaction=False) as pipe:
            for code, delta in deltas.items():
                pipe.incrby(clicks_cache_key(code), delta)
                pipe.sadd(DIRTY_CLICKS_SET, code)
            await pipe.execute()
    except RedisError as exc:
        logger.error("Failed to restore pending clicks after DB error: %s", exc)
