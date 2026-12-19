import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.api.health import router as health_router
from app.api.routes import router as url_router
from app.core.config import settings
from app.core.exceptions import (
    AliasAlreadyExistsError,
    AuthenticationRequiredError,
    InvalidTargetURLError,
    PermissionDeniedError,
    RateLimitExceededError,
    ReservedAliasError,
    ShortenerError,
    URLExpiredError,
    URLNotFoundError,
)
from app.core.logging import configure_logging, request_id_var
from app.core.metrics import HTTP_LATENCY, HTTP_REQUESTS
from app.db.database import SessionLocal
from app.db.redis import close_redis, get_redis, init_redis
from app.services.url_service import flush_pending_clicks, purge_expired_urls

configure_logging(settings.log_level)
logger = logging.getLogger(__name__)

EXCEPTION_STATUS_MAP: dict[type[ShortenerError], int] = {
    URLNotFoundError: status.HTTP_404_NOT_FOUND,
    URLExpiredError: status.HTTP_410_GONE,
    AliasAlreadyExistsError: status.HTTP_409_CONFLICT,
    ReservedAliasError: status.HTTP_400_BAD_REQUEST,
    InvalidTargetURLError: status.HTTP_400_BAD_REQUEST,
    AuthenticationRequiredError: status.HTTP_401_UNAUTHORIZED,
    PermissionDeniedError: status.HTTP_403_FORBIDDEN,
    RateLimitExceededError: status.HTTP_429_TOO_MANY_REQUESTS,
}


def _register_exception_handlers(fastapi_app: FastAPI) -> None:
    """Map domain exceptions to HTTP status codes at the API boundary."""
    for exc_type, status_code in EXCEPTION_STATUS_MAP.items():

        async def _handler(
            _request: Request,
            exc: ShortenerError,
            code: int = status_code,
        ) -> JSONResponse:
            headers = {}
            if isinstance(exc, RateLimitExceededError):
                headers["Retry-After"] = str(exc.retry_after_seconds)
            if isinstance(exc, AuthenticationRequiredError):
                headers["WWW-Authenticate"] = "Bearer"
            return JSONResponse(
                status_code=code, content={"detail": str(exc)}, headers=headers
            )

        fastapi_app.add_exception_handler(exc_type, _handler)


async def _periodic(name: str, interval_seconds: float, job) -> None:
    """Run `job(db)` forever; one failure never kills the loop."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            async with SessionLocal() as db:
                await job(db)
        except Exception:
            logger.exception("Background job %s failed", name)


async def _flush_job(db) -> None:
    await flush_pending_clicks(db, get_redis())


async def _purge_job(db) -> None:
    removed = await purge_expired_urls(db)
    if removed:
        logger.info("Purged %d expired links", removed)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_redis()
    tasks = [
        asyncio.create_task(
            _periodic("flush_clicks", settings.click_flush_interval_seconds, _flush_job)
        ),
        asyncio.create_task(
            _periodic("purge_expired", settings.purge_interval_seconds, _purge_job)
        ),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        try:
            async with SessionLocal() as db:
                await flush_pending_clicks(db, get_redis())
        except Exception:
            logger.exception("Final click flush on shutdown failed")
        await close_redis()


app = FastAPI(
    title="URL Shortener API",
    version="0.4.0",
    lifespan=lifespan,
    # Don't publish the API schema/explorer in production.
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
)

_register_exception_handlers(app)


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Request ID for log correlation + latency/status metrics per route."""
    incoming = request.headers.get("x-request-id", "")
    # Accept an upstream ID only if it's short and safe to put in log lines.
    if 0 < len(incoming) <= 64 and incoming.replace("-", "").isalnum():
        request_id = incoming
    else:
        request_id = uuid.uuid4().hex
    token = request_id_var.set(request_id)
    start = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        route = request.scope.get("route")
        # Label by route template ("/{short_code}"), never the raw path,
        # or every short code becomes its own metric series.
        route_label = getattr(route, "path", "unmatched")
        HTTP_LATENCY.labels(request.method, route_label).observe(time.perf_counter() - start)
        HTTP_REQUESTS.labels(request.method, route_label, str(status_code)).inc()
        request_id_var.reset(token)


# Health/metrics first so "/health/live" etc. aren't captured by "/{short_code}".
app.include_router(health_router)
app.include_router(url_router)
