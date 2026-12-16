from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import (
    AliasAlreadyExistsError,
    ReservedAliasError,
    URLExpiredError,
    URLNotFoundError,
)
from app.core.shortener import encode_base62
from app.models.url import URL


def _generate_unique_code(db: Session, row_id: int) -> str:
    """Generate a Base62 code that skips reserved words and existing custom aliases."""
    candidate = row_id + settings.id_offset
    short_code = encode_base62(candidate)
    while (
        short_code.lower() in settings.reserved_aliases
        or db.scalar(select(URL.id).where(URL.short_code == short_code)) is not None
    ):
        candidate += 1
        short_code = encode_base62(candidate)
    return short_code


def create_short_url(
    db: Session,
    original_url: str,
    custom_alias: str | None = None,
    expires_in_seconds: int | None = None,
) -> URL:
    """Create and persist a shortened URL, optionally with a custom alias and TTL."""
    expires_at = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds)
        if expires_in_seconds is not None
        else None
    )

    if custom_alias is not None:
        if custom_alias.lower() in settings.reserved_aliases:
            raise ReservedAliasError(f"Alias '{custom_alias}' is reserved")

        url_obj = URL(
            original_url=original_url,
            short_code=custom_alias,
            expires_at=expires_at,
        )
        db.add(url_obj)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise AliasAlreadyExistsError(
                f"Alias '{custom_alias}' is already in use"
            ) from exc
        db.refresh(url_obj)
        return url_obj

    url_obj = URL(original_url=original_url, expires_at=expires_at)
    db.add(url_obj)
    db.flush()  # Assigns auto-incremented id before encoding short_code

    url_obj.short_code = _generate_unique_code(db, url_obj.id)
    db.commit()
    db.refresh(url_obj)
    return url_obj


def resolve_and_track_url(db: Session, short_code: str) -> str:
    """Atomically increment click stats for an active short URL and return its target."""
    now = datetime.now(timezone.utc)
    stmt = (
        update(URL)
        .where(
            URL.short_code == short_code,
            or_(URL.expires_at.is_(None), URL.expires_at > now),
        )
        .values(
            clicks=URL.clicks + 1,
            last_accessed_at=now,
        )
        .returning(URL.original_url)
    )
    original_url = db.scalar(stmt)
    if original_url is not None:
        db.commit()
        return original_url

    existing = db.scalar(select(URL).where(URL.short_code == short_code))
    if existing is None:
        raise URLNotFoundError(f"Short URL '{short_code}' not found")
    raise URLExpiredError(f"Short URL '{short_code}' has expired")


def get_url_stats(db: Session, short_code: str) -> URL:
    """Fetch analytics and metadata for a short URL."""
    url_obj = db.scalar(select(URL).where(URL.short_code == short_code))
    if url_obj is None:
        raise URLNotFoundError(f"Short URL '{short_code}' not found")
    return url_obj