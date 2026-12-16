from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.schemas.url import ShortenRequest, ShortenResponse, URLStatsResponse
from app.services.url_service import (
    create_short_url,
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
def url_stats(short_code: str, db: Session = Depends(get_db)):
    return get_url_stats(db, short_code)


@router.get("/{short_code}")
def redirect_to_url(short_code: str, db: Session = Depends(get_db)):
    original_url = resolve_and_track_url(db, short_code)
    return RedirectResponse(
        url=original_url,
        status_code=status.HTTP_307_TEMPORARY_REDIRECT,
    )