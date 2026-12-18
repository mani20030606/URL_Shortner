import redis.asyncio as redis
from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.redis import get_redis
from app.schemas.url import ShortenRequest, ShortenResponse, URLStatsResponse
from app.services.url_service import (
    create_short_url,
    delete_short_url,
    get_url_stats,
    resolve_and_track_url,
)

router = APIRouter()


@router.post(
    "/shorten",
    response_model=ShortenResponse,
    status_code=status.HTTP_201_CREATED,
)
def shorten_url(
    payload: ShortenRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    original_url = str(payload.original_url)
    url_obj = create_short_url(
        db,
        original_url,
        custom_alias=payload.custom_alias,
        expires_in_seconds=payload.expires_in_seconds,
    )
    short_url = f"{request.base_url}{url_obj.short_code}"

    return ShortenResponse(
        short_code=url_obj.short_code,
        short_url=short_url,
        original_url=url_obj.original_url,
        expires_at=url_obj.expires_at,
    )


@router.get("/stats/{short_code}", response_model=URLStatsResponse)
async def url_stats(
    short_code: str,
    db: Session = Depends(get_db),
    cache: redis.Redis | None = Depends(get_redis),
):
    return await get_url_stats(db, cache, short_code)


@router.delete("/urls/{short_code}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_url(
    short_code: str,
    db: Session = Depends(get_db),
    cache: redis.Redis | None = Depends(get_redis),
):
    await delete_short_url(db, cache, short_code)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{short_code}")
async def redirect_to_url(
    short_code: str,
    db: Session = Depends(get_db),
    cache: redis.Redis | None = Depends(get_redis),
):
    original_url = await resolve_and_track_url(db, cache, short_code)
    return RedirectResponse(
        url=original_url,
        status_code=status.HTTP_307_TEMPORARY_REDIRECT,
    )