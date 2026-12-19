import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.core.config import settings
from app.db.redis import get_redis
from app.main import app
from app.models.url import URL
from app.services.cache_service import (
    EXPIRED_SENTINEL,
    MISSING_SENTINEL,
    clicks_cache_key,
    url_cache_key,
)
from app.services.url_service import flush_pending_clicks, purge_expired_urls


def _shorten(client, url="https://example.com/", **extra):
    res = client.post("/shorten", json={"original_url": url, **extra})
    assert res.status_code == 201, res.text
    return res.json()


# ------------------------------------------------------------------ health


def test_liveness(client):
    res = client.get("/health/live")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


def test_readiness_checks_db_and_redis(client):
    res = client.get("/health/ready")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "database": "ok", "redis": "ok"}


def test_readiness_degraded_without_redis(client):
    app.dependency_overrides[get_redis] = lambda: None
    res = client.get("/health/ready")
    assert res.status_code == 200
    assert res.json()["status"] == "degraded"


def test_metrics_endpoint_exposes_counters(client):
    _shorten(client)
    body = client.get("/metrics").text
    assert "http_requests_total" in body
    assert 'route="/shorten"' in body


def test_request_id_echoed(client):
    res = client.get("/health/live", headers={"X-Request-ID": "abc-123"})
    assert res.headers["X-Request-ID"] == "abc-123"
    generated = client.get("/health/live", headers={"X-Request-ID": "bad\nvalue"})
    assert generated.headers["X-Request-ID"] != "bad\nvalue"


# ------------------------------------------------------------ create/redirect


def test_shorten_and_redirect(client):
    data = _shorten(client, "https://github.com/")
    assert data["short_url"] == f"https://sho.rt/{data['short_code']}"
    assert data["management_token"]

    get_res = client.get(f"/{data['short_code']}", follow_redirects=False)
    assert get_res.status_code == 307
    assert get_res.headers["location"] == "https://github.com/"


def test_generated_codes_are_fixed_length_and_not_sequential(client):
    codes = [_shorten(client, f"https://example.com/{i}")["short_code"] for i in range(5)]
    assert all(len(code) == settings.code_min_length for code in codes)
    assert len(set(codes)) == 5
    # Consecutive IDs should not share a long common prefix.
    assert len({code[:3] for code in codes}) > 1


def test_invalid_url_rejected(client):
    response = client.post("/shorten", json={"original_url": "not-a-valid-url"})
    assert response.status_code == 422


def test_overlong_url_rejected(client):
    long_url = "https://example.com/" + "a" * 2100
    assert client.post("/shorten", json={"original_url": long_url}).status_code == 422


def test_self_referencing_url_rejected(client):
    res = client.post("/shorten", json={"original_url": "https://sho.rt/abc"})
    assert res.status_code == 400


def test_blocked_host_and_subdomains_rejected(client):
    for url in ("https://blocked.example/x", "https://a.blocked.example/x"):
        assert client.post("/shorten", json={"original_url": url}).status_code == 400
    assert client.post("/shorten", json={"original_url": "https://notblocked.example/"}).status_code == 201


def test_nonexistent_code_returns_404(client):
    assert client.get("/doesnotexist").status_code == 404


def test_click_tracking_and_stats(client):
    short_code = _shorten(client)["short_code"]

    initial_stats = client.get(f"/stats/{short_code}")
    assert initial_stats.status_code == 200
    assert initial_stats.json()["clicks"] == 0
    assert initial_stats.json()["last_accessed_at"] is None

    for _ in range(2):
        assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307

    assert client.get(f"/stats/{short_code}").json()["clicks"] == 2


def test_stats_nonexistent_code_returns_404(client):
    assert client.get("/stats/doesnotexist").status_code == 404


def test_custom_alias_and_duplicate_conflict(client):
    first = _shorten(client, "https://docs.python.org/", custom_alias="py-docs")
    assert first["short_code"] == "py-docs"

    redirect = client.get("/py-docs", follow_redirects=False)
    assert redirect.status_code == 307
    assert redirect.headers["location"] == "https://docs.python.org/"

    duplicate = client.post(
        "/shorten",
        json={"original_url": "https://fastapi.tiangolo.com/", "custom_alias": "py-docs"},
    )
    assert duplicate.status_code == 409


def test_reserved_alias_rejected(client):
    for alias in ("health", "metrics"):
        res = client.post(
            "/shorten", json={"original_url": "https://example.com/", "custom_alias": alias}
        )
        assert res.status_code == 400


def test_invalid_custom_alias_rejected(client):
    res = client.post(
        "/shorten", json={"original_url": "https://example.com/", "custom_alias": "bad/alias"}
    )
    assert res.status_code == 422


def test_rate_limit_on_shorten(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_shorten_per_minute", 2)
    assert client.post("/shorten", json={"original_url": "https://e.com/1"}).status_code == 201
    assert client.post("/shorten", json={"original_url": "https://e.com/2"}).status_code == 201
    limited = client.post("/shorten", json={"original_url": "https://e.com/3"})
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) > 0


def test_rate_limit_fails_open_without_redis(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_shorten_per_minute", 1)
    app.dependency_overrides[get_redis] = lambda: None
    for i in range(3):
        assert client.post("/shorten", json={"original_url": f"https://e.com/{i}"}).status_code == 201


# ------------------------------------------------------------------- expiry


def test_expired_url_returns_410_without_incrementing_clicks(client, db_session, fake_redis):
    data = _shorten(client, "https://example.com/temp", expires_in_seconds=60)
    short_code = data["short_code"]
    assert data["expires_at"] is not None

    past = datetime.now(timezone.utc) - timedelta(seconds=10)
    db_session.execute(update(URL).where(URL.short_code == short_code).values(expires_at=past))
    db_session.commit()

    assert client.get(f"/{short_code}", follow_redirects=False).status_code == 410
    assert asyncio.run(fake_redis.get(url_cache_key(short_code))) == EXPIRED_SENTINEL

    stats_res = client.get(f"/stats/{short_code}")
    assert stats_res.status_code == 200
    assert stats_res.json()["clicks"] == 0


def test_purge_removes_only_long_expired_links(client, db_session, run_with_db):
    old = _shorten(client, "https://example.com/old", expires_in_seconds=60)["short_code"]
    recent = _shorten(client, "https://example.com/recent", expires_in_seconds=60)["short_code"]
    permanent = _shorten(client, "https://example.com/forever")["short_code"]

    long_ago = datetime.now(timezone.utc) - timedelta(days=settings.expired_retention_days + 1)
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    db_session.execute(update(URL).where(URL.short_code == old).values(expires_at=long_ago))
    db_session.execute(update(URL).where(URL.short_code == recent).values(expires_at=yesterday))
    db_session.commit()

    assert run_with_db(purge_expired_urls) == 1
    remaining = set(db_session.scalars(select(URL.short_code)))
    assert remaining == {recent, permanent}


# -------------------------------------------------------------------- cache


def test_permanent_link_cached_with_bounded_ttl(client, db_session, fake_redis):
    short_code = _shorten(client, "https://redis.io/")["short_code"]

    # First redirect populates Redis; second redirect reads straight from Redis
    assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307
    assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307

    cached_val = asyncio.run(fake_redis.get(url_cache_key(short_code)))
    ttl = asyncio.run(fake_redis.ttl(url_cache_key(short_code)))
    pending_clicks = asyncio.run(fake_redis.get(clicks_cache_key(short_code)))

    assert cached_val == "https://redis.io/"
    # Every cache entry has a TTL, so volatile-lfu can evict it and a stale
    # entry can never live forever.
    max_ttl = settings.cache_ttl_seconds + settings.cache_ttl_jitter_seconds
    assert 0 < ttl <= max_ttl
    assert pending_clicks == "2"
    # Click buffers have no TTL, so volatile-lfu never evicts unflushed clicks.
    assert asyncio.run(fake_redis.ttl(clicks_cache_key(short_code))) == -1

    # DB clicks remain 0 until flush; /stats combines DB + Redis
    db_row = db_session.scalar(select(URL).where(URL.short_code == short_code))
    assert db_row.clicks == 0
    assert client.get(f"/stats/{short_code}").json()["clicks"] == 2


def test_expiring_link_cached_with_remaining_ttl(client, fake_redis):
    short_code = _shorten(client, "https://example.com/flash", expires_in_seconds=120)["short_code"]
    assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307
    ttl = asyncio.run(fake_redis.ttl(url_cache_key(short_code)))
    assert 0 < ttl <= 120


def test_missing_code_negative_cached(client, fake_redis):
    assert client.get("/missing99").status_code == 404
    assert asyncio.run(fake_redis.get(url_cache_key("missing99"))) == MISSING_SENTINEL
    ttl = asyncio.run(fake_redis.ttl(url_cache_key("missing99")))
    assert 0 < ttl <= 60


def test_creating_custom_alias_clears_negative_cache(client, fake_redis):
    assert client.get("/fresh-link").status_code == 404
    assert asyncio.run(fake_redis.get(url_cache_key("fresh-link"))) == MISSING_SENTINEL

    _shorten(client, "https://example.com/fresh", custom_alias="fresh-link")
    assert asyncio.run(fake_redis.get(url_cache_key("fresh-link"))) is None

    redirect_res = client.get("/fresh-link", follow_redirects=False)
    assert redirect_res.status_code == 307
    assert redirect_res.headers["location"] == "https://example.com/fresh"


def test_cache_fill_does_not_overwrite_delete_marker(client, run_with_db, fake_redis):
    """Race: a redirect read the row before the delete committed, then tries to
    cache the old URL after the delete wrote its 'missing' marker."""
    from app.services.cache_service import set_cached_url

    asyncio.run(fake_redis.set(url_cache_key("racy"), MISSING_SENTINEL, ex=60))
    client.portal.call(
        lambda: set_cached_url(fake_redis, "racy", "https://old.example/", 3600, only_if_absent=True)
    )
    assert asyncio.run(fake_redis.get(url_cache_key("racy"))) == MISSING_SENTINEL


def test_waits_for_concurrent_fill_instead_of_hitting_db(client, fake_redis, monkeypatch):
    """Stampede protection: if another request holds the fill lock, we read the
    value it caches instead of querying the database ourselves."""
    import app.services.url_service as svc
    from app.services.cache_service import fill_lock_key

    asyncio.run(fake_redis.set(fill_lock_key("hot"), "1", px=5000))

    async def other_request_fills(_cache, _code):
        await fake_redis.set(url_cache_key("hot"), "https://hot.example/", ex=60)
        return "https://hot.example/"

    async def db_must_not_be_called(*_args):
        raise AssertionError("database should not be queried")

    monkeypatch.setattr(svc, "_wait_for_fill", other_request_fills)
    monkeypatch.setattr(svc, "_load_from_db", db_must_not_be_called)

    res = client.get("/hot", follow_redirects=False)
    assert res.status_code == 307
    assert res.headers["location"] == "https://hot.example/"


# ------------------------------------------------------------------- delete


def test_delete_requires_credentials(client):
    _shorten(client, custom_alias="locked")
    res = client.delete("/urls/locked")
    assert res.status_code == 401
    assert res.headers["WWW-Authenticate"] == "Bearer"


def test_delete_with_wrong_token_forbidden(client):
    _shorten(client, custom_alias="locked2")
    res = client.delete("/urls/locked2", headers={"Authorization": "Bearer nope"})
    assert res.status_code == 403
    assert client.get("/locked2", follow_redirects=False).status_code == 307


def test_admin_key_can_delete_any_link(client):
    _shorten(client, custom_alias="adminme")
    assert client.delete("/urls/adminme", headers={"X-API-Key": "wrong"}).status_code == 403
    assert client.delete("/urls/adminme", headers={"X-API-Key": "test-admin-key"}).status_code == 204


def test_delete_soft_deletes_db_and_invalidates_redis(client, db_session, fake_redis):
    token = _shorten(client, "https://example.com/remove-me", custom_alias="delme")[
        "management_token"
    ]
    auth = {"Authorization": f"Bearer {token}"}

    # Warm Redis cache and buffer 1 click
    assert client.get("/delme", follow_redirects=False).status_code == 307

    assert client.delete("/urls/delme", headers=auth).status_code == 204

    # Redis immediately blocks deleted link and clears pending clicks
    assert asyncio.run(fake_redis.get(url_cache_key("delme"))) == MISSING_SENTINEL
    assert asyncio.run(fake_redis.get(clicks_cache_key("delme"))) is None

    # DB retains row with deleted_at set so short_code cannot be hijacked
    db_row = db_session.scalar(select(URL).where(URL.short_code == "delme"))
    assert db_row is not None
    assert db_row.deleted_at is not None

    assert client.get("/delme", follow_redirects=False).status_code == 404
    assert client.get("/stats/delme").status_code == 404
    assert client.delete("/urls/delme", headers=auth).status_code == 404


# ----------------------------------------------------------- click flushing


def test_flush_pending_clicks_persists_to_db(client, db_session, fake_redis, run_with_db):
    short_code = _shorten(client, "https://example.com/flush")["short_code"]

    for _ in range(3):
        assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307

    assert run_with_db(flush_pending_clicks, fake_redis) == 3

    db_row = db_session.scalar(select(URL).where(URL.short_code == short_code))
    assert db_row.clicks == 3
    assert db_row.last_accessed_at is not None
    assert asyncio.run(fake_redis.get(clicks_cache_key(short_code))) is None
    assert client.get(f"/stats/{short_code}").json()["clicks"] == 3


def test_graceful_fallback_when_redis_unavailable(client, db_session, run_with_db):
    app.dependency_overrides[get_redis] = lambda: None
    short_code = _shorten(client, "https://example.com/noredis")["short_code"]

    assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307
    assert client.get(f"/{short_code}", follow_redirects=False).status_code == 307

    # Clicks are buffered in memory (no per-click UPDATE) and still visible in stats
    assert client.get(f"/stats/{short_code}").json()["clicks"] == 2
    db_row = db_session.scalar(select(URL).where(URL.short_code == short_code))
    assert db_row.clicks == 0

    assert run_with_db(flush_pending_clicks, None) == 2
    db_session.expire_all()
    db_row = db_session.scalar(select(URL).where(URL.short_code == short_code))
    assert db_row.clicks == 2
