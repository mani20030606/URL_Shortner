import asyncio

import redis.asyncio as redis
from fastapi import APIRouter, Depends, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.metrics import render_metrics
from app.db.database import get_db
from app.db.redis import breaker, get_redis

router = APIRouter()

CHECK_TIMEOUT_SECONDS = 2.0


@router.get("/health/live")
async def liveness():
    """Is the process up? No dependency checks: a DB outage must not make
    the orchestrator restart every healthy container."""
    return {"status": "ok"}


@router.get("/health/ready")
async def readiness(
    db: AsyncSession = Depends(get_db),
    cache: redis.Redis | None = Depends(get_redis),
):
    """Can this instance serve traffic? The DB is required; Redis is optional
    (the app degrades without it), so Redis down reports 'degraded', not 503."""
    checks: dict[str, str] = {}

    try:
        await asyncio.wait_for(db.execute(text("SELECT 1")), CHECK_TIMEOUT_SECONDS)
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "unavailable"

    if cache is None:
        checks["redis"] = "unavailable"
    else:
        try:
            await asyncio.wait_for(cache.ping(), CHECK_TIMEOUT_SECONDS)
            breaker.reset()
            checks["redis"] = "ok"
        except Exception:
            checks["redis"] = "unavailable"

    if checks["database"] != "ok":
        overall, code = "unavailable", status.HTTP_503_SERVICE_UNAVAILABLE
    elif checks["redis"] != "ok":
        overall, code = "degraded", status.HTTP_200_OK
    else:
        overall, code = "ok", status.HTTP_200_OK
    return JSONResponse(status_code=code, content={"status": overall, **checks})


@router.get("/metrics", include_in_schema=False)
async def metrics():
    body, content_type = render_metrics()
    return Response(content=body, media_type=content_type)
