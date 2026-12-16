from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.api.routes import router as url_router
from app.core.exceptions import (
    AliasAlreadyExistsError,
    ReservedAliasError,
    ShortenerError,
    URLExpiredError,
    URLNotFoundError,
)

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Schema is managed by Alembic; Phase 3 resources (e.g., Redis) will connect here.
    yield


app = FastAPI(
    title="URL Shortener API",
    version="0.2.0",
    lifespan=lifespan,
)

_register_exception_handlers(app)


@app.get("/health")
def health_check():
    return {"status": "ok", "message": "URL Shortener is running"}


app.include_router(url_router)