from datetime import datetime, timezone

from sqlalchemy import BigInteger, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base

# BIGINT in Postgres (no overflow at ~2.1B); plain INTEGER on SQLite, where only
# "INTEGER PRIMARY KEY" gets auto-increment.
BigIntType = BigInteger().with_variant(Integer, "sqlite")


class URL(Base):
    __tablename__ = "urls"

    id: Mapped[int] = mapped_column(BigIntType, primary_key=True, autoincrement=True)
    short_code: Mapped[str | None] = mapped_column(
        String(16), unique=True, index=True, nullable=True
    )
    original_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    clicks: Mapped[int] = mapped_column(BigIntType, default=0, nullable=False)
    # SHA-256 of the owner's management token; NULL for links created before it existed.
    management_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    last_accessed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True,
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
