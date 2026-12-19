import logging
import time

import redis.asyncio as redis

from app.core.config import settings

logger = logging.getLogger(__name__)

redis_client: redis.Redis | None = None


class CircuitBreaker:
    """Skip Redis entirely for a cooldown period after a failure.

    Without this, every request during a Redis outage would wait for a socket
    timeout before falling back to the database.
    """

    def __init__(self, cooldown_seconds: float) -> None:
        self.cooldown_seconds = cooldown_seconds
        self._open_until = 0.0

    @property
    def is_open(self) -> bool:
        return time.monotonic() < self._open_until

    def record_failure(self, exc: Exception) -> None:
        if not self.is_open:
            logger.warning(
                "Redis error (%s); bypassing Redis for %.1fs", exc, self.cooldown_seconds
            )
        self._open_until = time.monotonic() + self.cooldown_seconds

    def reset(self) -> None:
        self._open_until = 0.0


breaker = CircuitBreaker(settings.redis_circuit_cooldown_seconds)


async def init_redis() -> redis.Redis:
    """Create the shared client. It is created even if Redis is down right now:
    redis-py reconnects on the next command, so the app recovers by itself."""
    global redis_client
    redis_client = redis.from_url(
        settings.redis_url,
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=settings.redis_socket_timeout_seconds,
        socket_timeout=settings.redis_socket_timeout_seconds,
        health_check_interval=30,
    )
    try:
        await redis_client.ping()
    except redis.RedisError as exc:
        breaker.record_failure(exc)
    return redis_client


async def close_redis() -> None:
    global redis_client
    if redis_client is not None:
        await redis_client.aclose()
        redis_client = None


def get_redis() -> redis.Redis | None:
    """FastAPI dependency returning the shared Redis client (None if not initialised)."""
    return redis_client
