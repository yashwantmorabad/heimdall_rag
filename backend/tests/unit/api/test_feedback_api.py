"""Unit tests for POST /v1/feedback (Piece 5)."""

from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models.feedback import Feedback
from app.db.models.tenant import Tenant
from app.main import app
from app.services.feedback import create_feedback
from app.services.tracing import record_trace

TENANT_A = UUID("aaaaaaaa-0000-0000-0000-000000000001")
TENANT_B = UUID("bbbbbbbb-0000-0000-0000-000000000002")


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def tenants(db_session):
    await db_session.execute(
        pg_insert(Tenant).values(
            [
                {"id": TENANT_A, "name": "feedback-api-a"},
                {"id": TENANT_B, "name": "feedback-api-b"},
            ]
        ).on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()


@pytest.fixture
async def key_a(db_session, tenants):
    from app.services.keys import create_api_key

    _, full_key = await create_api_key(db_session, TENANT_A, "Feedback Key", ["query"])
    return {"X-API-Key": full_key}


async def _seed_trace(db_session, tenant_id: UUID) -> UUID:
    trace = await record_trace(
        db_session,
        trace_id=uuid4(),
        tenant_id=tenant_id,
        api_key_id=None,
        status="answered",
        refused=False,
        latency_ms=10,
        question=None,
        spans=[],
    )
    return trace.id


class TestFeedbackEndpoint:
    async def test_401_missing_key(self, client):
        response = await client.post(
            "/v1/feedback", json={"trace_id": str(uuid4()), "rating": "up"}
        )
        assert response.status_code == 401

    async def test_403_without_query_scope(self, client, db_session, tenants):
        from app.services.keys import create_api_key

        trace_id = await _seed_trace(db_session, TENANT_A)
        _, full_key = await create_api_key(db_session, TENANT_A, "Docs Key", ["documents"])

        response = await client.post(
            "/v1/feedback",
            json={"trace_id": str(trace_id), "rating": "up"},
            headers={"X-API-Key": full_key},
        )

        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "forbidden"

    async def test_201_creates_feedback(self, client, key_a, db_session, tenants):
        trace_id = await _seed_trace(db_session, TENANT_A)

        response = await client.post(
            "/v1/feedback",
            json={"trace_id": str(trace_id), "rating": "up", "comment": "Helpful answer"},
            headers=key_a,
        )

        assert response.status_code == 201
        body = response.json()
        assert body["trace_id"] == str(trace_id)
        assert body["rating"] == "up"
        assert body["comment"] == "Helpful answer"
        assert body["id"]

        stored = (await db_session.execute(select(Feedback))).scalars().all()
        assert len(stored) == 1

    async def test_201_whitespace_comment_becomes_null(self, client, key_a, db_session, tenants):
        trace_id = await _seed_trace(db_session, TENANT_A)

        response = await client.post(
            "/v1/feedback",
            json={"trace_id": str(trace_id), "rating": "down", "comment": "   "},
            headers=key_a,
        )

        assert response.status_code == 201
        assert response.json()["comment"] is None

    async def test_201_max_length_comment_accepted(self, client, key_a, db_session, tenants):
        trace_id = await _seed_trace(db_session, TENANT_A)

        response = await client.post(
            "/v1/feedback",
            json={"trace_id": str(trace_id), "rating": "up", "comment": "x" * 1000},
            headers=key_a,
        )

        assert response.status_code == 201

    async def test_409_duplicate_feedback(self, client, key_a, db_session, tenants):
        trace_id = await _seed_trace(db_session, TENANT_A)

        first = await client.post(
            "/v1/feedback",
            json={"trace_id": str(trace_id), "rating": "up"},
            headers=key_a,
        )
        second = await client.post(
            "/v1/feedback",
            json={"trace_id": str(trace_id), "rating": "down"},
            headers=key_a,
        )

        assert first.status_code == 201
        assert second.status_code == 409
        assert second.json()["detail"]["code"] == "feedback_exists"

    async def test_404_foreign_tenant_trace(self, client, key_a, db_session, tenants):
        foreign_trace_id = await _seed_trace(db_session, TENANT_B)

        response = await client.post(
            "/v1/feedback",
            json={"trace_id": str(foreign_trace_id), "rating": "up"},
            headers=key_a,
        )

        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "trace_not_found"

    async def test_404_missing_trace(self, client, key_a, tenants):
        response = await client.post(
            "/v1/feedback",
            json={"trace_id": str(uuid4()), "rating": "up"},
            headers=key_a,
        )
        assert response.status_code == 404

    async def test_422_invalid_rating(self, client, key_a, db_session, tenants):
        trace_id = await _seed_trace(db_session, TENANT_A)

        response = await client.post(
            "/v1/feedback",
            json={"trace_id": str(trace_id), "rating": "sideways"},
            headers=key_a,
        )

        assert response.status_code == 422

    async def test_422_comment_over_limit(self, client, key_a, db_session, tenants):
        trace_id = await _seed_trace(db_session, TENANT_A)

        response = await client.post(
            "/v1/feedback",
            json={"trace_id": str(trace_id), "rating": "up", "comment": "x" * 1001},
            headers=key_a,
        )

        assert response.status_code == 422