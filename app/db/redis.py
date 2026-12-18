import logging

import redis.asyncio as redis
from redis.exceptions import RedisError

from app.core.config import settings

logger = logging.getLogger(__name__)

redis_client: redis.Redis | None = None


async def init_redis() -> redis.Redis | None:
    """Initialize the shared async Redis client and verify connectivity."""
    global redis_client
    client = redis.from_url(
        settings.redis_url,
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )
    try:
        await client.ping()
        redis_client = client
    except RedisError as exc:
        logger.warning("Redis unavailable at startup (%s); falling back to DB", exc)
        await client.aclose()
        redis_client = None
    return redis_client


async def close_redis() -> None:
    """Close the shared Redis connection pool cleanly on shutdown."""
    global redis_client
    if redis_client is not None:
        await redis_client.aclose()
        redis_client = None


def get_redis() -> redis.Redis | None:
    """FastAPI dependency returning the active Redis client, or None if unavailable."""
    return redis_client
