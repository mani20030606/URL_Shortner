import redis.asyncio as redis
from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import RateLimitExceededError
from app.core.metrics import RATE_LIMITED
from app.db.database import get_db
from app.db.redis import get_redis
from app.schemas.url import ShortenRequest, ShortenResponse, URLStatsResponse
from app.services.cache_service import check_rate_limit
from app.services.url_service import (
    create_short_url,
    delete_short_url,
    get_url_stats,
    resolve_and_track_url,
)

router = APIRouter()


def service_base_url(request: Request) -> str:
    """Public origin for building short links.

    In production this always comes from PUBLIC_BASE_URL: behind a load
    balancer request.base_url is the internal address, and the Host header
    is attacker-controlled.
    """
    return settings.public_base_url or str(request.base_url).rstrip("/")


def client_ip(request: Request) -> str:
    # uvicorn --proxy-headers rewrites request.client from X-Forwarded-For,
    # but only for proxies listed in --forwarded-allow-ips.
    return request.client.host if request.client else "unknown"


async def shorten_rate_limit(
    request: Request,
    cache: redis.Redis | None = Depends(get_redis),
) -> None:
    allowed, retry_after = await check_rate_limit(
        cache, "shorten", client_ip(request), settings.rate_limit_shorten_per_minute
    )
    if not allowed:
        RATE_LIMITED.inc()
        raise RateLimitExceededError("Too many links created; slow down", retry_after)


def bearer_token(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip() or None
    return None


@router.post(
    "/shorten",
    response_model=ShortenResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(shorten_rate_limit)],
)
async def shorten_url(
    payload: ShortenRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    cache: redis.Redis | None = Depends(get_redis),
):
    base_url = service_base_url(request)
    created = await create_short_url(
        db,
        str(payload.original_url),
        service_base_url=base_url,
        custom_alias=payload.custom_alias,
        expires_in_seconds=payload.expires_in_seconds,
        cache=cache,
    )
    url_obj = created.url
    return ShortenResponse(
        short_code=url_obj.short_code,
        short_url=f"{base_url}/{url_obj.short_code}",
        original_url=url_obj.original_url,
        expires_at=url_obj.expires_at,
        management_token=created.management_token,
    )


@router.get("/stats/{short_code}", response_model=URLStatsResponse)
async def url_stats(
    short_code: str,
    db: AsyncSession = Depends(get_db),
    cache: redis.Redis | None = Depends(get_redis),
):
    return await get_url_stats(db, cache, short_code)


@router.delete("/urls/{short_code}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_url(
    short_code: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
    cache: redis.Redis | None = Depends(get_redis),
):
    await delete_short_url(
        db,
        cache,
        short_code,
        management_token=bearer_token(authorization),
        api_key=x_api_key,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{short_code}")
async def redirect_to_url(
    short_code: str,
    db: AsyncSession = Depends(get_db),
    cache: redis.Redis | None = Depends(get_redis),
):
    original_url = await resolve_and_track_url(db, cache, short_code)
    # 307 (not 301) on purpose: browsers don't cache it, so every click is counted.
    return RedirectResponse(url=original_url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)
