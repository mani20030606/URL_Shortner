import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.db.redis import get_redis
from app.main import app
from app.models.url import URL
from app.services.cache_service import (
    EXPIRED_SENTINEL,
    MISSING_SENTINEL,
    clicks_cache_key,
    url_cache_key,
)
from app.services.url_service import flush_pending_clicks


def test_health_check(client):
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["redis"] == "connected"


def test_shorten_and_redirect(client):
    post_res = client.post(
        "/shorten",
        json={"original_url": "https://github.com/"},
    )
    assert post_res.status_code == 201
    short_code = post_res.json()["short_code"]

    get_res = client.get(f"/{short_code}", follow_redirects=False)
    assert get_res.status_code == 307
    assert get_res.headers["location"] == "https://github.com/"


def test_invalid_url_rejected(client):
    response = client.post("/shorten", json={"original_url": "not-a-valid-url"})
    assert response.status_code == 422


def test_nonexistent_code_returns_404(client):
    response = client.get("/doesnotexist")
    assert response.status_code == 404


def test_click_tracking_and_stats(client):
    post_res = client.post(
        "/shorten",
        json={"original_url": "https://example.com/"},
    )
    assert post_res.status_code == 201
    short_code = post_res.json()["short_code"]

    initial_stats = client.get(f"/stats/{short_code}")
    assert initial_stats.status_code == 200
    assert initial_stats.json()["clicks"] == 0
    assert initial_stats.json()["last_accessed_at"] is None

    for _ in range(2):
        res = client.get(f"/{short_code}", follow_redirects=False)
        assert res.status_code == 307

    updated_stats = client.get(f"/stats/{short_code}")
    assert updated_stats.status_code == 200
    assert updated_stats.json()["clicks"] == 2


def test_stats_nonexistent_code_returns_404(client):
    response = client.get("/stats/doesnotexist")
    assert response.status_code == 404


def test_custom_alias_and_duplicate_conflict(client):
    first = client.post(
        "/shorten",
        json={
            "original_url": "https://docs.python.org/",
            "custom_alias": "py-docs",
        },
    )
    assert first.status_code == 201
    assert first.json()["short_code"] == "py-docs"

    redirect = client.get("/py-docs", follow_redirects=False)
    assert redirect.status_code == 307
    assert redirect.headers["location"] == "https://docs.python.org/"

    duplicate = client.post(
        "/shorten",
        json={
            "original_url": "https://fastapi.tiangolo.com/",
            "custom_alias": "py-docs",
        },
    )
    assert duplicate.status_code == 409


def test_reserved_alias_rejected(client):
    response = client.post(
        "/shorten",
        json={
            "original_url": "https://example.com/",
            "custom_alias": "health",
        },
    )
    assert response.status_code == 400


def test_invalid_custom_alias_rejected(client):
    response = client.post(
        "/shorten",
        json={
            "original_url": "https://example.com/",
            "custom_alias": "bad/alias",
        },
    )
    assert response.status_code == 422


def test_expired_url_returns_410_without_incrementing_clicks(
    client, db_session, fake_redis
):
    post_res = client.post(
        "/shorten",
        json={
            "original_url": "https://example.com/temp",
            "expires_in_seconds": 60,
        },
    )
    assert post_res.status_code == 201
    data = post_res.json()
    short_code = data["short_code"]
    assert data["expires_at"] is not None

    past = datetime.now(timezone.utc) - timedelta(seconds=10)
    db_session.execute(
        update(URL).where(URL.short_code == short_code).values(expires_at=past)
    )
    db_session.commit()

    expired_res = client.get(f"/{short_code}", follow_redirects=False)
    assert expired_res.status_code == 410

    cached_val = asyncio.run(fake_redis.get(url_cache_key(short_code)))
    assert cached_val == EXPIRED_SENTINEL

    stats_res = client.get(f"/stats/{short_code}")
    assert stats_res.status_code == 200
    assert stats_res.json()["clicks"] == 0


def test_permanent_link_cached_without_ttl_for_lfu(client, db_session, fake_redis):
    post_res = client.post("/shorten", json={"original_url": "https://redis.io/"})
    short_code = post_res.json()["short_code"]

    # First redirect populates Redis; second redirect reads straight from Redis
    assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307
    assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307

    cached_val = asyncio.run(fake_redis.get(url_cache_key(short_code)))
    ttl = asyncio.run(fake_redis.ttl(url_cache_key(short_code)))
    pending_clicks = asyncio.run(fake_redis.get(clicks_cache_key(short_code)))

    assert cached_val == "https://redis.io/"
    assert ttl == -1  # No TTL on permanent links (managed by allkeys-lfu)
    assert pending_clicks == "2"

    # DB clicks remain 0 until flush; /stats combines DB + Redis
    db_row = db_session.scalar(select(URL).where(URL.short_code == short_code))
    assert db_row.clicks == 0
    assert client.get(f"/stats/{short_code}").json()["clicks"] == 2


def test_expiring_link_cached_with_remaining_ttl(client, fake_redis):
    post_res = client.post(
        "/shorten",
        json={"original_url": "https://example.com/flash", "expires_in_seconds": 120},
    )
    short_code = post_res.json()["short_code"]

    assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307
    ttl = asyncio.run(fake_redis.ttl(url_cache_key(short_code)))
    assert 0 < ttl <= 120


def test_missing_code_negative_cached(client, fake_redis):
    assert client.get("/missing99").status_code == 404
    cached_val = asyncio.run(fake_redis.get(url_cache_key("missing99")))
    ttl = asyncio.run(fake_redis.ttl(url_cache_key("missing99")))
    assert cached_val == MISSING_SENTINEL
    assert 0 < ttl <= 60


def test_delete_soft_deletes_db_and_invalidates_redis(client, db_session, fake_redis):
    post_res = client.post(
        "/shorten",
        json={"original_url": "https://example.com/remove-me", "custom_alias": "delme"},
    )
    assert post_res.status_code == 201

    # Warm Redis cache and buffer 1 click
    assert client.get("/delme", follow_redirects=False).status_code == 307

    del_res = client.delete("/urls/delme")
    assert del_res.status_code == 204

    # Redis immediately blocks deleted link and clears pending clicks
    assert asyncio.run(fake_redis.get(url_cache_key("delme"))) == MISSING_SENTINEL
    assert asyncio.run(fake_redis.get(clicks_cache_key("delme"))) is None

    # DB retains row with deleted_at set so short_code cannot be hijacked
    db_row = db_session.scalar(select(URL).where(URL.short_code == "delme"))
    assert db_row is not None
    assert db_row.deleted_at is not None

    assert client.get("/delme", follow_redirects=False).status_code == 404
    assert client.get("/stats/delme").status_code == 404
    assert client.delete("/urls/delme").status_code == 404


def test_flush_pending_clicks_persists_to_db(client, db_session, fake_redis):
    post_res = client.post("/shorten", json={"original_url": "https://example.com/flush"})
    short_code = post_res.json()["short_code"]

    for _ in range(3):
        assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307

    flushed = asyncio.run(flush_pending_clicks(db_session, fake_redis))
    assert flushed == 3

    db_session.expire_all()
    db_row = db_session.scalar(select(URL).where(URL.short_code == short_code))
    assert db_row.clicks == 3
    assert db_row.last_accessed_at is not None
    assert asyncio.run(fake_redis.get(clicks_cache_key(short_code))) is None
    assert client.get(f"/stats/{short_code}").json()["clicks"] == 3


def test_graceful_fallback_when_redis_unavailable(client, db_session):
    app.dependency_overrides[get_redis] = lambda: None
    post_res = client.post("/shorten", json={"original_url": "https://example.com/noredis"})
    short_code = post_res.json()["short_code"]

    assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307
    assert client.get(f"/stats/{short_code}").json()["clicks"] == 1
    db_row = db_session.scalar(select(URL).where(URL.short_code == short_code))
    assert db_row.clicks == 1