"""Unit tests for tracing behavior of POST /v1/query (Piece 3).

Verifies: trace stored on success/refusal/error, spans carry safe
attributes only, and quota 429 creates NO trace.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.main import app
from app.rag.pipeline import PipelineResult
from app.rag.retrieval.vector_search import RetrievedChunk

TENANT_ID = UUID("44444444-4444-4444-4444-444444444444")
DOC_ID = UUID("33333333-3333-3333-3333-333333333333")
CHUNK_ID = UUID("55555555-5555-5555-5555-555555555555")


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def api_key_headers(db_session):
    """Create a test API key with 'query' scope and return headers."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.db.models.tenant import Tenant
    from app.services.keys import create_api_key

    await db_session.execute(
        pg_insert(Tenant).values(id=TENANT_ID, name="trace-query-tenant")
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()

    _, full_key = await create_api_key(db_session, TENANT_ID, "Trace Key", ["query"])
    return {"X-API-Key": full_key}


@pytest.fixture
def query_settings():
    """Settings used by the query endpoint (patched into app.api.v1.query)."""
    return SimpleNamespace(
        max_question_length=2000,
        monthly_query_quota=1000,
        llm_model_name="fake-model",
    )


@pytest.fixture
def trace_settings():
    """Settings used by record_trace (patched into app.services.tracing)."""
    return SimpleNamespace(
        trace_store_question_preview=True,
        trace_question_preview_length=200,
    )


def _mock_result(refused: bool = False) -> PipelineResult:
    chunk = RetrievedChunk(
        document_id=DOC_ID,
        filename="test.pdf",
        page=1,
        chunk_index=0,
        context="The late fee is $1 per day.",
        distance=0.5 if refused else 0.1,
        chunk_id=CHUNK_ID,
    )
    return PipelineResult(
        answer="I couldn't find enough information." if refused else "The late fee is $1 per day [1].",
        sources=[chunk],
        refused=refused,
        refusal_reason="guardrail" if refused else None,
        top_distance=0.5 if refused else 0.1,
        timings={"search_ms": 50, "llm_ms": 0 if refused else 100, "total_ms": 50 if refused else 150},
    )


class TestQueryTracing:
    async def test_success_creates_trace_with_spans(
        self, client, api_key_headers, db_session, query_settings, trace_settings
    ):
        from app.db.models.span import Span
        from app.db.models.trace import Trace

        with patch("app.api.v1.query.get_settings", return_value=query_settings), \
             patch("app.services.tracing.get_settings", return_value=trace_settings), \
             patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            mock_answer.return_value = _mock_result()
            response = await client.post(
                "/v1/query",
                json={"question": "What is the late fee?"},
                headers=api_key_headers,
            )

        assert response.status_code == 200

        # TASK-063: the response carries the trace id so feedback can link to it
        header = response.headers.get("x-trace-id")
        assert header is not None

        trace = (await db_session.execute(select(Trace))).scalar_one()
        assert UUID(header) == trace.id  # header matches the stored trace
        assert trace.status == "answered"
        assert trace.refused is False
        assert trace.tenant_id == TENANT_ID
        assert trace.question_preview == "What is the late fee?"
        assert trace.latency_ms >= 0

        spans = (await db_session.execute(select(Span).order_by(Span.name))).scalars().all()
        by_name = {s.name: s for s in spans}
        assert set(by_name) == {"llm", "search"}

        search = by_name["search"]
        assert search.attributes["chunk_ids"] == [str(CHUNK_ID)]
        assert search.attributes["document_ids"] == [str(DOC_ID)]
        assert search.attributes["count"] == 1
        assert search.attributes["distances"] == [0.1]
        assert search.duration_ms == 50

        llm = by_name["llm"]
        assert llm.attributes["model"] == "fake-model"
        assert llm.attributes["prompt_tokens"] > 0
        assert llm.attributes["completion_tokens"] > 0
        assert llm.duration_ms == 100

        # Privacy: no filenames or prompt/context text anywhere in span attributes
        for span in spans:
            assert "filename" not in span.attributes
            flat = str(span.attributes)
            assert "test.pdf" not in flat
            assert "late fee" not in flat

    async def test_refusal_creates_refused_trace_without_llm_span(
        self, client, api_key_headers, db_session, query_settings, trace_settings
    ):
        from app.db.models.span import Span
        from app.db.models.trace import Trace

        with patch("app.api.v1.query.get_settings", return_value=query_settings), \
             patch("app.services.tracing.get_settings", return_value=trace_settings), \
             patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            mock_answer.return_value = _mock_result(refused=True)
            response = await client.post(
                "/v1/query",
                json={"question": "Unanswerable question"},
                headers=api_key_headers,
            )

        assert response.status_code == 200

        trace = (await db_session.execute(select(Trace))).scalar_one()
        assert trace.status == "refused"
        assert trace.refused is True

        spans = (await db_session.execute(select(Span))).scalars().all()
        assert [s.name for s in spans] == ["search"]  # guardrail refused: LLM never ran

    async def test_quota_429_creates_no_trace(self, client, api_key_headers, db_session):
        from app.db.models.trace import Trace

        quota_settings = SimpleNamespace(
            max_question_length=2000,
            monthly_query_quota=0,  # quota already exhausted
            llm_model_name="fake-model",
        )
        with patch("app.api.v1.query.get_settings", return_value=quota_settings):
            response = await client.post(
                "/v1/query",
                json={"question": "test"},
                headers=api_key_headers,
            )

        assert response.status_code == 429
        assert (await db_session.execute(select(Trace))).scalars().all() == []

    async def test_503_creates_error_trace(
        self, client, api_key_headers, db_session, query_settings, trace_settings
    ):
        from app.db.models.span import Span
        from app.db.models.trace import Trace

        with patch("app.api.v1.query.get_settings", return_value=query_settings), \
             patch("app.services.tracing.get_settings", return_value=trace_settings), \
             patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            mock_answer.side_effect = RuntimeError("Cannot reach Ollama. Is it running?")
            response = await client.post(
                "/v1/query",
                json={"question": "test"},
                headers=api_key_headers,
            )

        assert response.status_code == 503

        trace = (await db_session.execute(select(Trace))).scalar_one()
        assert trace.status == "error"
        assert trace.refused is False

        spans = (await db_session.execute(select(Span))).scalars().all()
        assert spans == []  # pipeline failed before any span completed
