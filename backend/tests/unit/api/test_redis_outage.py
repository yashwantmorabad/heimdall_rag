"""Redis outage: traces and feedback stay reachable (ADR-014)."""

from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.main import app
from app.services.keys import create_api_key
from app.services.tracing import record_trace

TENANT_A = UUID("eeeeeeee-0000-0000-0000-000000000001")


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def key_headers(db_session):
    from app.db.models.tenant import Tenant

    await db_session.execute(
        pg_insert(Tenant).values(id=TENANT_A, name="outage-tenant")
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()

    # admin reads traces, query writes feedback: one key with both
    _, full_key = await create_api_key(db_session, TENANT_A, "Outage Key", ["admin", "query"])
    return {"X-API-Key": full_key}


async def _seed_trace(db_session, tenant_id):
    return await record_trace(
        db_session,
        trace_id=uuid4(),
        tenant_id=tenant_id,
        api_key_id=None,
        status="answered",
        refused=False,
        latency_ms=5,
        question=None,
        spans=[],
    )


class TestRedisOutage:
    async def test_traces_list_stays_reachable(self, client, key_headers, db_session):
        from app.main import app

        app.state.redis.available = False  # Redis down, same pattern as test_rate_limit.py
        try:
            await _seed_trace(db_session, TENANT_A)
            response = await client.get("/v1/traces", headers=key_headers)
        finally:
            app.state.redis.available = True

        assert response.status_code == 200
        assert response.json()["total"] == 1

    async def test_trace_detail_stays_reachable(self, client, key_headers, db_session):
        from app.main import app

        app.state.redis.available = False
        try:
            trace = await _seed_trace(db_session, TENANT_A)
            response = await client.get(f"/v1/traces/{trace.id}", headers=key_headers)
        finally:
            app.state.redis.available = True

        assert response.status_code == 200
        assert response.json()["id"] == str(trace.id)

    async def test_feedback_stays_reachable(self, client, key_headers, db_session):
        from app.main import app

        app.state.redis.available = False
        try:
            trace = await _seed_trace(db_session, TENANT_A)
            response = await client.post(
                "/v1/feedback",
                json={"trace_id": str(trace.id), "rating": "up"},
                headers=key_headers,
            )
        finally:
            app.state.redis.available = True

        assert response.status_code == 201
        assert response.json()["rating"] == "up"