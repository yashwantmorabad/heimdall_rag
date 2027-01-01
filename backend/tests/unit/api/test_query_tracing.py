"""Unit tests for tracing behavior of POST /v1/query (Piece 3).

Verifies: trace stored on success/refusal/error, spans carry safe
attributes only, and quota 429 creates NO trace.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, MagicMock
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
        embedding_model="fake-embed",
        max_distance_threshold=0.42,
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
        assert set(by_name) == {"embed", "llm", "result", "search"}

        embed = by_name["embed"]
        assert embed.attributes["model"] == "fake-embed"
        assert embed.attributes["question_tokens"] > 0

        assert by_name["result"].attributes["result_type"] == "answered"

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
        assert trace.refusal_reason == "guardrail"

        spans = (await db_session.execute(select(Span).order_by(Span.name))).scalars().all()
        assert [s.name for s in spans] == ["embed", "guardrail", "result", "search"]
        by_name = {s.name: s for s in spans}
        assert by_name["guardrail"].attributes["threshold"] == 0.42
        assert by_name["guardrail"].attributes["top_distance"] == 0.5
        assert by_name["result"].attributes["result_type"] == "refused_guardrail"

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

class TestTraceFailureSafety:
    """Gap 1: a failing trace write must not change the query response."""

    async def test_query_response_and_usage_survive_trace_failure(
        self, client, api_key_headers, db_session, query_settings
    ):
        from sqlalchemy import select as sa_select

        from app.db.models.trace import Trace
        from app.db.models.usage_event import UsageEvent

        fake_session = MagicMock()
        fake_session.add = MagicMock()
        fake_session.flush = AsyncMock()
        fake_session.commit = AsyncMock(side_effect=RuntimeError("db exploded"))
        fake_session.rollback = AsyncMock()
        fake_session.close = AsyncMock()
        # the real code calls async_sessionmaker(...)() - TWO calls:
        # first it builds a factory, then it calls the factory to get a session
        fake_maker = MagicMock(return_value=fake_session)
        fake_factory = MagicMock(return_value=fake_maker)

        with patch("app.api.v1.query.get_settings", return_value=query_settings), \
            patch("app.services.tracing.async_sessionmaker", fake_factory), \
            patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            mock_answer.return_value = _mock_result()
            response = await client.post(
                "/v1/query",
                json={"question": "What is the late fee?"},
                headers=api_key_headers,
            )

        assert response.status_code == 200
        assert response.json()["answer"] == "The late fee is $1 per day [1]."
        # the caller's session is untouched by tracing: usage still recorded
        usage_rows = (await db_session.execute(sa_select(UsageEvent))).scalars().all()
        assert len(usage_rows) == 1
        # the trace write failed and was swallowed
        assert (await db_session.execute(sa_select(Trace))).scalars().all() == []


class TestNoDocumentsResult:
    """Gap 2: "no chunks at all" is now a refusal with reason no_documents."""

    async def test_no_documents_creates_refused_trace(
        self, client, api_key_headers, db_session, query_settings, trace_settings
    ):
        from app.db.models.span import Span
        from app.db.models.trace import Trace
        from app.rag.pipeline import PipelineResult

        no_docs = PipelineResult(
            answer="No relevant chunks found for the question.",
            sources=[],
            refused=True,
            refusal_reason="no_documents",
            top_distance=None,
            timings={"embed_ms": 5, "search_ms": 10, "llm_ms": 0, "total_ms": 15},
        )

        with patch("app.api.v1.query.get_settings", return_value=query_settings),              patch("app.services.tracing.get_settings", return_value=trace_settings),              patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            mock_answer.return_value = no_docs
            response = await client.post(
                "/v1/query",
                json={"question": "Anything"},
                headers=api_key_headers,
            )

        assert response.status_code == 200
        assert response.json()["refused"] is True
        assert response.json()["refusal_reason"] == "no_documents"

        trace = (await db_session.execute(select(Trace))).scalar_one()
        assert trace.status == "refused"
        assert trace.refused is True
        assert trace.refusal_reason == "no_documents"

        spans = (await db_session.execute(select(Span).order_by(Span.name))).scalars().all()
        assert [s.name for s in spans] == ["embed", "result", "search"]  # no guardrail, no llm
        by_name = {s.name: s for s in spans}
        assert by_name["search"].attributes["count"] == 0
        assert by_name["result"].attributes["result_type"] == "refused_no_documents"
