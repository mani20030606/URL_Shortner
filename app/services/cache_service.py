"""Every Redis interaction lives here.

All functions degrade gracefully: a Redis error (or an open circuit breaker)
never fails the request, it just means "act as if Redis wasn't there".
"""
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import redis.asyncio as redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.metrics import REDIS_ERRORS
from app.db.redis import breaker

logger = logging.getLogger(__name__)

MISSING_SENTINEL = "__MISSING__"
EXPIRED_SENTINEL = "__EXPIRED__"
DIRTY_CLICKS_SET = "dirty_clicks"

T = TypeVar("T")


class _Unavailable:
    """Marker meaning Redis was skipped or failed."""


UNAVAILABLE = _Unavailable()


def url_cache_key(short_code: str) -> str:
    return f"url:{short_code}"


def clicks_cache_key(short_code: str) -> str:
    return f"clicks:{short_code}"


def fill_lock_key(short_code: str) -> str:
    return f"lock:fill:{short_code}"


async def _run(
    cache: redis.Redis | None,
    operation: str,
    fn: Callable[[redis.Redis], Awaitable[T]],
) -> T | _Unavailable:
    if cache is None or breaker.is_open:
        return UNAVAILABLE
    try:
        return await fn(cache)
    except (RedisError, OSError) as exc:
        REDIS_ERRORS.labels(operation).inc()
        breaker.record_failure(exc)
        return UNAVAILABLE


def is_available(cache: redis.Redis | None) -> bool:
    return cache is not None and not breaker.is_open


def positive_cache_ttl(remaining_seconds: int | None) -> int:
    """Every cache entry gets a TTL (with jitter so keys don't expire together).

    A TTL bounds how long any stale entry can survive, e.g. if a delete
    happened while Redis was unreachable. Expiring links never outlive
    their own expiry.
    """
    ttl = settings.cache_ttl_seconds + random.randint(0, settings.cache_ttl_jitter_seconds)
    if remaining_seconds is not None:
        ttl = min(ttl, remaining_seconds)
    return max(1, ttl)


# ---------------------------------------------------------------- URL cache


async def get_cached_url(cache: redis.Redis | None, short_code: str) -> str | None:
    result = await _run(cache, "get", lambda c: c.get(url_cache_key(short_code)))
    return None if result is UNAVAILABLE else result


async def set_cached_url(
    cache: redis.Redis | None,
    short_code: str,
    value: str,
    ttl_seconds: int,
    *,
    only_if_absent: bool = False,
) -> None:
    """SET with a TTL. `only_if_absent` (SET NX) is used when filling from the DB,
    so a fill that raced with a delete can't overwrite the delete's
    "missing" marker with the old URL."""
    await _run(
        cache,
        "set",
        lambda c: c.set(url_cache_key(short_code), value, ex=ttl_seconds, nx=only_if_absent),
    )


async def clear_cached_url(cache: redis.Redis | None, short_code: str) -> None:
    """Remove any stale entry (e.g. a negative cache) for a newly created link."""
    await _run(cache, "delete", lambda c: c.delete(url_cache_key(short_code)))


async def invalidate_as_missing(cache: redis.Redis | None, short_code: str) -> None:
    """Block a deleted link in Redis and drop its pending click buffer."""

    async def _do(c: redis.Redis) -> Any:
        async with c.pipeline(transaction=False) as pipe:
            pipe.set(
                url_cache_key(short_code),
                MISSING_SENTINEL,
                ex=settings.negative_cache_ttl_seconds,
            )
            pipe.delete(clicks_cache_key(short_code))
            pipe.srem(DIRTY_CLICKS_SET, short_code)
            return await pipe.execute()

    if await _run(cache, "invalidate", _do) is UNAVAILABLE:
        logger.warning(
            "Could not invalidate %s in Redis; stale entry expires within its TTL",
            short_code,
        )


# ------------------------------------------------------ stampede protection


async def acquire_fill_lock(cache: redis.Redis | None, short_code: str) -> bool | None:
    """Try to become the one request that loads this code from the DB.

    True: we hold the lock. False: someone else is loading it.
    None: Redis unavailable, just go to the DB.
    """
    result = await _run(
        cache,
        "lock",
        lambda c: c.set(fill_lock_key(short_code), "1", nx=True, px=settings.cache_fill_lock_ms),
    )
    if result is UNAVAILABLE:
        return None
    return bool(result)


async def release_fill_lock(cache: redis.Redis | None, short_code: str) -> None:
    await _run(cache, "unlock", lambda c: c.delete(fill_lock_key(short_code)))


# ------------------------------------------------------------ click buffer


async def record_click(cache: redis.Redis | None, short_code: str) -> bool:
    """Increment the click buffer in Redis; False if Redis is unavailable."""

    async def _do(c: redis.Redis) -> Any:
        async with c.pipeline(transaction=False) as pipe:
            pipe.incr(clicks_cache_key(short_code))
            pipe.sadd(DIRTY_CLICKS_SET, short_code)
            return await pipe.execute()

    return await _run(cache, "record_click", _do) is not UNAVAILABLE


async def get_pending_clicks(cache: redis.Redis | None, short_code: str) -> int:
    result = await _run(cache, "get", lambda c: c.get(clicks_cache_key(short_code)))
    if result is UNAVAILABLE or result is None:
        return 0
    try:
        return int(result)
    except ValueError:
        return 0


async def pop_pending_click_deltas(
    cache: redis.Redis | None,
    batch_size: int,
) -> dict[str, int]:
    """Atomically drain a batch of pending click counters from Redis.

    SPOP hands each code to exactly one flusher, so many workers/replicas
    can flush concurrently without double counting.
    """

    async def _do(c: redis.Redis) -> dict[str, int]:
        codes = await c.spop(DIRTY_CLICKS_SET, batch_size)
        if not codes:
            return {}
        if isinstance(codes, str):
            codes = [codes]
        async with c.pipeline(transaction=False) as pipe:
            for code in codes:
                pipe.getdel(clicks_cache_key(code))
            values = await pipe.execute()

        deltas: dict[str, int] = {}
        for code, raw in zip(codes, values):
            if raw is not None and int(raw) > 0:
                deltas[code] = int(raw)
        return deltas

    result = await _run(cache, "drain_clicks", _do)
    return {} if result is UNAVAILABLE else result


async def restore_pending_click_deltas(
    cache: redis.Redis | None,
    deltas: dict[str, int],
) -> bool:
    """Re-queue click counts into Redis after a failed DB flush."""
    if not deltas:
        return True

    async def _do(c: redis.Redis) -> Any:
        async with c.pipeline(transaction=False) as pipe:
            for code, delta in deltas.items():
                pipe.incrby(clicks_cache_key(code), delta)
                pipe.sadd(DIRTY_CLICKS_SET, code)
            return await pipe.execute()

    return await _run(cache, "restore_clicks", _do) is not UNAVAILABLE


# ------------------------------------------------------------ rate limiting


async def check_rate_limit(
    cache: redis.Redis | None,
    bucket: str,
    identity: str,
    limit: int,
    window_seconds: int = 60,
) -> tuple[bool, int]:
    """Fixed-window counter. Returns (allowed, retry_after_seconds).

    Fails open: if Redis is down we'd rather accept traffic than reject all of it.
    """
    if limit <= 0:
        return True, 0
    now = int(time.time())
    window = now // window_seconds
    key = f"ratelimit:{bucket}:{identity}:{window}"
    retry_after = window_seconds - (now % window_seconds)

    async def _do(c: redis.Redis) -> Any:
        async with c.pipeline(transaction=False) as pipe:
            pipe.incr(key)
            pipe.expire(key, window_seconds)
            return await pipe.execute()

    result = await _run(cache, "rate_limit", _do)
    if result is UNAVAILABLE:
        return True, 0
    return result[0] <= limit, retry_after
