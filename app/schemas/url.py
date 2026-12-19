from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator


class ShortenRequest(BaseModel):
    original_url: HttpUrl
    custom_alias: str | None = Field(
        default=None,
        min_length=3,
        max_length=16,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    expires_in_seconds: int | None = Field(default=None, gt=0, le=10 * 365 * 24 * 3600)

    @field_validator("original_url")
    @classmethod
    def _fits_column(cls, value: HttpUrl) -> HttpUrl:
        # The DB column is VARCHAR(2048): reject early with a 422, not a 500.
        if len(str(value)) > 2048:
            raise ValueError("URL must be at most 2048 characters")
        return value


class ShortenResponse(BaseModel):
    short_code: str
    short_url: str
    original_url: str
    expires_at: datetime | None = None
    management_token: str = Field(
        description="Shown once. Send as 'Authorization: Bearer <token>' to delete this link."
    )


class URLStatsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    short_code: str
    original_url: str
    clicks: int
    created_at: datetime
    last_accessed_at: datetime | None = None
    expires_at: datetime | None = None
