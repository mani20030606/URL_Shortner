import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.api.routes import router as url_router
from app.core.config import settings
from app.core.exceptions import (
    AliasAlreadyExistsError,
    ReservedAliasError,
    ShortenerError,
    URLExpiredError,
    URLNotFoundError,
)
from app.db.database import SessionLocal
from app.db.redis import close_redis, get_redis, init_redis
from app.services.url_service import flush_pending_clicks

logger = logging.getLogger(__name__)

EXCEPTION_STATUS_MAP: dict[type[ShortenerError], int] = {
    URLNotFoundError: status.HTTP_404_NOT_FOUND,
    URLExpiredError: status.HTTP_410_GONE,
    AliasAlreadyExistsError: status.HTTP_409_CONFLICT,
    ReservedAliasError: status.HTTP_400_BAD_REQUEST,
}


def _register_exception_handlers(fastapi_app: FastAPI) -> None:
    """Map domain exceptions to HTTP status codes at the API boundary."""
    for exc_type, status_code in EXCEPTION_STATUS_MAP.items():

        async def _handler(
            _request: Request,
            exc: ShortenerError,
            code: int = status_code,
        ) -> JSONResponse:
            return JSONResponse(status_code=code, content={"detail": str(exc)})

        fastapi_app.add_exception_handler(exc_type, _handler)


async def _flush_clicks_loop() -> None:
    """Periodically flush buffered Redis click counts into the primary database."""
    while True:
        await asyncio.sleep(settings.click_flush_interval_seconds)
        try:
            with SessionLocal() as db:
                await flush_pending_clicks(db, get_redis())
        except Exception:
            logger.exception("Unexpected error in periodic click flush loop")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_redis()
    flush_task = asyncio.create_task(_flush_clicks_loop())
    try:
        yield
    finally:
        flush_task.cancel()
        with suppress(asyncio.CancelledError):
            await flush_task
        with SessionLocal() as db:
            await flush_pending_clicks(db, get_redis())
        await close_redis()


app = FastAPI(
    title="URL Shortener API",
    version="0.3.0",
    lifespan=lifespan,
)

_register_exception_handlers(app)


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "message": "URL Shortener is running",
        "redis": "connected" if get_redis() is not None else "unavailable",
    }


app.include_router(url_router)