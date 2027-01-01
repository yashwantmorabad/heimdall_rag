import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.main import app
from app.db.models.tenant import Tenant
from app.db.models.usage_event import UsageEvent
from app.rag.pipeline import PipelineResult
from app.rag.retrieval.vector_search import RetrievedChunk
from app.services.keys import create_api_key

TENANT_ID = UUID("11111111-1111-1111-1111-111111111111")


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def key_and_headers(db_session):
    """Create a tenant and a key with query + documents scopes."""
    await db_session.execute(
        pg_insert(Tenant).values(id=TENANT_ID, name="usage-test-tenant")
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()

    api_key, full_key = await create_api_key(db_session, TENANT_ID, "Usage Test Key", ["query", "documents"])
    return api_key, {"X-API-Key": full_key}


async def _count_events(db_session, kind=None):
    stmt = select(func.count(UsageEvent.id))
    if kind is not None:
        stmt = stmt.where(UsageEvent.kind == kind)
    return (await db_session.execute(stmt)).scalar_one()


def _pipeline_result(refused: bool) -> PipelineResult:
    chunk = RetrievedChunk(
        document_id=UUID("33333333-3333-3333-3333-333333333333"),
        filename="test.pdf",
        page=1,
        chunk_index=0,
        context="Some content",
        distance=0.5 if refused else 0.1,
    )
    return PipelineResult(
        answer="I couldn't find enough information." if refused else "The answer is [1].",
        sources=[chunk],
        refused=refused,
        refusal_reason="guardrail" if refused else None,
        top_distance=chunk.distance,
        timings={"search_ms": 50, "llm_ms": 0 if refused else 100, "total_ms": 50},
    )


class TestQueryUsageRecording:
    async def test_accepted_query_records_one_event(self, client, key_and_headers, db_session):
        api_key, headers = key_and_headers
        with patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            mock_answer.return_value = _pipeline_result(refused=False)
            response = await client.post("/v1/query", json={"question": "What is X?"}, headers=headers)

        assert response.status_code == 200
        assert await _count_events(db_session, "query") == 1
        row = (await db_session.execute(select(UsageEvent))).scalar_one()
        assert row.tenant_id == TENANT_ID
        assert row.api_key_id == api_key.id
        assert row.tokens is None

    async def test_guardrail_refusal_records_one_event(self, client, key_and_headers, db_session):
        _, headers = key_and_headers
        with patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            mock_answer.return_value = _pipeline_result(refused=True)
            response = await client.post("/v1/query", json={"question": "Unanswerable?"}, headers=headers)

        assert response.status_code == 200
        assert response.json()["refused"] is True
        assert await _count_events(db_session, "query") == 1

    async def test_rejected_query_records_no_event(self, client, key_and_headers, db_session):
        _, headers = key_and_headers
        response = await client.post("/v1/query", json={"question": ""}, headers=headers)

        assert response.status_code == 422
        assert await _count_events(db_session) == 0


class TestUploadUsageRecording:
    async def test_accepted_upload_records_one_event_with_bytes(self, client, key_and_headers, db_session):
        api_key, headers = key_and_headers
        content = b"Hello usage world"

        async def mock_enqueue(*args, **kwargs):
            return None

        with patch("app.api.v1.documents.enqueue_ingestion_job", mock_enqueue):
            response = await client.post(
                "/v1/documents",
                files={"file": ("usage.txt", io.BytesIO(content), "text/plain")},
                headers=headers,
            )

        assert response.status_code == 202
        assert await _count_events(db_session, "upload") == 1
        row = (await db_session.execute(select(UsageEvent))).scalar_one()
        assert row.kind == "upload"
        assert row.tenant_id == TENANT_ID
        assert row.api_key_id == api_key.id
        assert row.bytes == len(content)

    async def test_rejected_upload_records_no_event(self, client, key_and_headers, db_session):
        _, headers = key_and_headers

        response = await client.post(
            "/v1/documents",
            files={"file": ("notes.exe", io.BytesIO(b"nope"), "application/octet-stream")},
            headers=headers,
        )

        assert response.status_code == 422
        assert await _count_events(db_session) == 0

class TestQueryQuota:
    async def test_over_quota_returns_429_without_calling_pipeline(self, client, key_and_headers, db_session):
        _, headers = key_and_headers
        # Give the tenant one query event; quota is 1 -> already at the limit
        db_session.add(UsageEvent(tenant_id=TENANT_ID, api_key_id=None, kind="query"))
        await db_session.commit()

        fake_settings = SimpleNamespace(monthly_query_quota=1)
        with patch("app.api.v1.query.get_settings", return_value=fake_settings):
            with patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
                response = await client.post("/v1/query", json={"question": "What is X?"}, headers=headers)

        assert response.status_code == 429
        assert response.json()["detail"]["code"] == "quota_exceeded"
        mock_answer.assert_not_called()
        assert await _count_events(db_session, "query") == 1

    async def test_under_quota_allows_query(self, client, key_and_headers, db_session):
        _, headers = key_and_headers

        # llm_model_name/embedding_model needed since the LLM and embed spans read them
        fake_settings = SimpleNamespace(
            monthly_query_quota=10, llm_model_name="fake-model", embedding_model="fake-embed"
        )
        with patch("app.api.v1.query.get_settings", return_value=fake_settings):
            with patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
                mock_answer.return_value = _pipeline_result(refused=False)
                response = await client.post("/v1/query", json={"question": "What is X?"}, headers=headers)

        assert response.status_code == 200
        assert await _count_events(db_session, "query") == 1

class TestUsageEndpoint:
    async def test_returns_current_month_usage(self, client, key_and_headers, db_session):
        _, headers = key_and_headers
        db_session.add_all([
            UsageEvent(tenant_id=TENANT_ID, api_key_id=None, kind="query"),
            UsageEvent(tenant_id=TENANT_ID, api_key_id=None, kind="upload", bytes=120),
        ])
        await db_session.commit()

        fake_settings = SimpleNamespace(monthly_query_quota=1000)
        with patch("app.api.v1.usage.get_settings", return_value=fake_settings):
            response = await client.get("/v1/usage", headers=headers)

        assert response.status_code == 200
        body = response.json()
        assert body["queries_used"] == 1
        assert body["uploads"] == 1
        assert body["bytes_uploaded"] == 120
        assert body["query_quota"] == 1000
        assert body["queries_remaining"] == 999
        assert body["period_start"].endswith("-01T00:00:00+00:00")
        assert body["quota_resets_at"] == body["period_end"]

    async def test_is_tenant_scoped(self, client, key_and_headers, db_session):
        _, headers = key_and_headers
        other_tenant = UUID("22222222-2222-2222-2222-222222222222")
        await db_session.execute(
            pg_insert(Tenant).values(id=other_tenant, name="other-usage-tenant")
            .on_conflict_do_nothing(index_elements=["id"])
        )
        await db_session.commit()
        db_session.add_all([
            UsageEvent(tenant_id=TENANT_ID, api_key_id=None, kind="query"),
            UsageEvent(tenant_id=other_tenant, api_key_id=None, kind="query"),
        ])
        await db_session.commit()

        response = await client.get("/v1/usage", headers=headers)
        assert response.status_code == 200
        assert response.json()["queries_used"] == 1

    async def test_requires_api_key(self, client):
        response = await client.get("/v1/usage")
        assert response.status_code == 401