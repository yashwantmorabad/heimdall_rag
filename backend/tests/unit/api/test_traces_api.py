"""Unit tests for GET /v1/traces and GET /v1/traces/{id} (Piece 4)."""

from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects.postgresql import insert as pg_insert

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
        pg_insert(TenantModel).values(
            [
                {"id": TENANT_A, "name": "traces-api-a"},
                {"id": TENANT_B, "name": "traces-api-b"},
            ]
        ).on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()


@pytest.fixture
async def key_a(db_session, tenants):
    from app.services.keys import create_api_key

    _, full_key = await create_api_key(db_session, TENANT_A, "Traces Key", ["query"])
    return {"X-API-Key": full_key}


async def _seed_trace(db_session, tenant_id, *, status="answered", refused=False, with_spans=False):
    from datetime import datetime, timezone

    spans = []
    if with_spans:
        spans = [
            SpanData(
                name="search",
                started_at=datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc),
                duration_ms=42,
                status="ok",
                attributes={
                    "chunk_ids": [str(uuid4())],
                    "document_ids": [str(uuid4())],
                    "count": 1,
                    "distances": [0.11],
                },
            ),
            SpanData(
                name="llm",
                started_at=datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc),
                duration_ms=99,
                status="ok",
                attributes={"model": "fake-model", "prompt_tokens": 10, "completion_tokens": 3},
            ),
        ]
    return await record_trace(
        db_session,
        trace_id=uuid4(),
        tenant_id=tenant_id,
        api_key_id=None,
        status=status,
        refused=refused,
        latency_ms=141,
        question="What is the late fee?",
        spans=spans,
    )


from app.db.models.tenant import Tenant as TenantModel  # noqa: E402
from app.services.tracing import SpanData  # noqa: E402


class TestListTraces:
    async def test_401_missing_key(self, client):
        response = await client.get("/v1/traces")
        assert response.status_code == 401

    async def test_list_is_tenant_scoped(self, client, key_a, db_session, tenants):
        await _seed_trace(db_session, TENANT_A)
        await _seed_trace(db_session, TENANT_B)

        response = await client.get("/v1/traces", headers=key_a)

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert len(body["items"]) == 1
        assert body["items"][0]["question_preview"] == "What is the late fee?"
        assert body["limit"] == 50
        assert body["offset"] == 0

    async def test_list_status_filter(self, client, key_a, db_session, tenants):
        await _seed_trace(db_session, TENANT_A, status="answered")
        await _seed_trace(db_session, TENANT_A, status="refused", refused=True)
        await _seed_trace(db_session, TENANT_A, status="error")

        response = await client.get("/v1/traces", headers=key_a, params={"status": "refused"})

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert body["items"][0]["status"] == "refused"
        assert body["items"][0]["refused"] is True

    async def test_list_invalid_status_422(self, client, key_a, tenants):
        response = await client.get("/v1/traces", headers=key_a, params={"status": "bogus"})
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "invalid_status"

    async def test_list_pagination_newest_first(self, client, key_a, db_session, tenants):
        first = await _seed_trace(db_session, TENANT_A, status="answered")
        second = await _seed_trace(db_session, TENANT_A, status="refused", refused=True)

        response = await client.get("/v1/traces", headers=key_a, params={"limit": 1})

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 2
        assert len(body["items"]) == 1
        assert body["items"][0]["id"] == str(second.id)  # newest first

        response = await client.get(
            "/v1/traces", headers=key_a, params={"limit": 1, "offset": 1}
        )
        body = response.json()
        assert body["items"][0]["id"] == str(first.id)

    async def test_list_limit_cap_100(self, client, key_a, tenants):
        response = await client.get("/v1/traces", headers=key_a, params={"limit": 500})
        assert response.status_code == 422  # FastAPI Query constraint


class TestTraceDetail:
    async def test_detail_returns_spans_and_feedback(
        self, client, key_a, db_session, tenants
    ):
        from app.db.models.feedback import Feedback

        trace = await _seed_trace(db_session, TENANT_A, with_spans=True)
        await create_feedback(
            db_session, tenant_id=TENANT_A, trace_id=trace.id, rating="up", comment="Helpful"
        )

        response = await client.get(f"/v1/traces/{trace.id}", headers=key_a)

        assert response.status_code == 200
        body = response.json()
        assert body["id"] == str(trace.id)
        assert body["status"] == "answered"
        assert body["latency_ms"] == 141

        assert len(body["spans"]) == 2
        by_name = {s["name"]: s for s in body["spans"]}
        assert by_name["search"]["duration_ms"] == 42
        assert by_name["search"]["attributes"]["count"] == 1
        assert by_name["llm"]["attributes"]["model"] == "fake-model"

        assert body["feedback"]["rating"] == "up"
        assert body["feedback"]["comment"] == "Helpful"

    async def test_detail_without_feedback_returns_null(
        self, client, key_a, db_session, tenants
    ):
        trace = await _seed_trace(db_session, TENANT_A)

        response = await client.get(f"/v1/traces/{trace.id}", headers=key_a)

        assert response.status_code == 200
        assert response.json()["feedback"] is None
        assert response.json()["spans"] == []

    async def test_detail_foreign_tenant_404(self, client, key_a, db_session, tenants):
        foreign = await _seed_trace(db_session, TENANT_B)

        response = await client.get(f"/v1/traces/{foreign.id}", headers=key_a)

        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "trace_not_found"

    async def test_detail_missing_404(self, client, key_a, tenants):
        response = await client.get(f"/v1/traces/{uuid4()}", headers=key_a)
        assert response.status_code == 404