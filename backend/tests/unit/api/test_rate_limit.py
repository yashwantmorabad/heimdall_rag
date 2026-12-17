from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.main import app
from app.db.models.tenant import Tenant
from app.services.keys import create_api_key

TENANT_ID = UUID("11111111-1111-1111-1111-111111111111")

# The limiter buckets counters by the current minute. A test that makes two
# requests could straddle a minute boundary and get a fresh counter on the
# second call, so the clock is frozen for those tests.
FROZEN_TIME = 1000.0


def _frozen_clock():
    return patch("app.services.rate_limit.time", return_value=FROZEN_TIME)


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def key_and_headers(db_session):
    await db_session.execute(
        pg_insert(Tenant).values(id=TENANT_ID, name="rate-limit-tenant")
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()

    api_key, full_key = await create_api_key(
        db_session, TENANT_ID, "Rate Limit Key", ["query", "documents"]
    )
    return api_key, {"X-API-Key": full_key}


@pytest.fixture
async def admin_headers(db_session):
    await db_session.execute(
        pg_insert(Tenant).values(id=TENANT_ID, name="rate-limit-tenant")
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()

    api_key, full_key = await create_api_key(
        db_session, TENANT_ID, "Rate Limit Admin Key", ["admin", "query", "documents"]
    )
    return api_key, {"X-API-Key": full_key}


def _settings(ip_limit=120, key_limit=60):
    return SimpleNamespace(
        rate_limit_per_ip_per_minute=ip_limit,
        rate_limit_per_minute=key_limit,
        rate_limit_redis_timeout_seconds=0.5,
    )


class TestRateLimit:
    async def test_request_under_the_limit_passes(self, client, key_and_headers):
        _, headers = key_and_headers
        with patch("app.api.deps.get_settings", return_value=_settings()):
            response = await client.get("/v1/usage", headers=headers)
        assert response.status_code == 200

    async def test_ip_limit_returns_429_with_retry_after(self, client, key_and_headers):
        _, headers = key_and_headers
        with patch("app.api.deps.get_settings", return_value=_settings(ip_limit=1)), _frozen_clock():
            first = await client.get("/v1/usage", headers=headers)
            second = await client.get("/v1/usage", headers=headers)

        assert first.status_code == 200
        assert second.status_code == 429
        assert second.json()["detail"]["code"] == "rate_limited"
        assert int(second.headers["Retry-After"]) >= 1

    async def test_key_limit_returns_429(self, client, key_and_headers):
        _, headers = key_and_headers
        with patch("app.api.deps.get_settings", return_value=_settings(key_limit=1)), _frozen_clock():
            first = await client.get("/v1/usage", headers=headers)
            second = await client.get("/v1/usage", headers=headers)

        assert first.status_code == 200
        assert second.status_code == 429

    async def test_ip_limit_is_checked_before_the_key_is_verified(self, client):
        # No API key at all: the IP limit must answer first (429), not 401.
        with patch("app.api.deps.get_settings", return_value=_settings(ip_limit=0)):
            response = await client.get("/v1/usage")

        assert response.status_code == 429
        assert response.json()["detail"]["code"] == "rate_limited"

    async def test_x_forwarded_for_is_ignored(self, client, key_and_headers):
        _, headers = key_and_headers
        with patch("app.api.deps.get_settings", return_value=_settings(ip_limit=1)), _frozen_clock():
            first = await client.get("/v1/usage", headers={**headers, "X-Forwarded-For": "1.2.3.4"})
            second = await client.get("/v1/usage", headers={**headers, "X-Forwarded-For": "5.6.7.8"})

        assert first.status_code == 200
        assert second.status_code == 429

    async def test_redis_down_fails_closed_for_query(self, client, key_and_headers):
        _, headers = key_and_headers
        app.state.redis.available = False
        with patch("app.api.deps.get_settings", return_value=_settings()):
            with patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
                response = await client.post("/v1/query", json={"question": "What is X?"}, headers=headers)

        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "service_unavailable"
        mock_answer.assert_not_called()

    async def test_redis_down_allows_usage(self, client, key_and_headers):
        _, headers = key_and_headers
        app.state.redis.available = False
        with patch("app.api.deps.get_settings", return_value=_settings()):
            response = await client.get("/v1/usage", headers=headers)

        assert response.status_code == 200

    async def test_redis_down_allows_key_management(self, client, admin_headers):
        _, headers = admin_headers
        app.state.redis.available = False
        with patch("app.api.deps.get_settings", return_value=_settings()):
            response = await client.get("/v1/keys", headers=headers)

        assert response.status_code == 200