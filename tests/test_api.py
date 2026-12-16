from datetime import datetime, timedelta, timezone

from sqlalchemy import update

from app.models.url import URL


def test_health_check(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_shorten_and_redirect(client):
    # 1. Create a short URL
    post_res = client.post(
        "/shorten",
        json={"original_url": "https://github.com/"},
    )
    assert post_res.status_code == 201
    data = post_res.json()
    short_code = data["short_code"]

    # 2. Test the redirect without actually calling github.com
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
    assert updated_stats.json()["last_accessed_at"] is not None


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


def test_expired_url_returns_410_without_incrementing_clicks(client, db_session):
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

    # Force expiration in the test DB deterministically without sleeping
    past = datetime.now(timezone.utc) - timedelta(seconds=10)
    db_session.execute(
        update(URL).where(URL.short_code == short_code).values(expires_at=past)
    )
    db_session.commit()

    expired_res = client.get(f"/{short_code}", follow_redirects=False)
    assert expired_res.status_code == 410

    stats_res = client.get(f"/stats/{short_code}")
    assert stats_res.status_code == 200
    assert stats_res.json()["clicks"] == 0