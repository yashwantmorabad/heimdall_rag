from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models.span import Span
from app.db.models.tenant import Tenant
from app.db.models.trace import Trace
from app.services.tracing import SpanData, record_trace

TENANT_A = UUID("aaaaaaaa-0000-0000-0000-000000000001")
TENANT_B = UUID("bbbbbbbb-0000-0000-0000-000000000002")
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

@pytest.fixture
async def tenants(db_session):
    """Create two tenants that can own traces."""
    await db_session.execute(
        pg_insert(Tenant).values(
            [
                {"id": TENANT_A, "name": "trace-tenant-a"},
                {"id": TENANT_B, "name": "trace-tenant-b"},
            ]
        ).on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()
    return TENANT_A, TENANT_B


def _settings(store_preview: bool, length: int) -> SimpleNamespace:
    return SimpleNamespace(
        trace_store_question_preview=store_preview,
        trace_question_preview_length=length,
    )


def _spans() -> list[SpanData]:
    return [
        SpanData(
            name="search",
            started_at=NOW,
            duration_ms=10,
            status="ok",
            attributes={
                "chunk_ids": ["11111111-1111-1111-1111-111111111111"],
                "document_ids": ["22222222-2222-2222-2222-222222222222"],
                "count": 1,
                "distances": [0.12],
            },
        ),
        SpanData(
            name="llm",
            started_at=NOW,
            duration_ms=20,
            status="ok",
            attributes={
                "model": "fake-model",
                "prompt_tokens": 11,
                "completion_tokens": 7,
            },
        ),
    ]

class TestRecordTrace:
    async def test_stores_trace_and_spans(self, db_session, tenants):
        tenant_id, _ = tenants
        trace_id = uuid4()

        with patch(
            "app.services.tracing.get_settings",
            return_value=_settings(True, 200),
        ):
            trace = await record_trace(
                db_session,
                trace_id=trace_id,
                tenant_id=tenant_id,
                api_key_id=None,
                status="answered",
                refused=False,
                latency_ms=30,
                question="What is the late fee?",
                spans=_spans(),
            )

        stored_trace = (
            await db_session.execute(select(Trace).where(Trace.id == trace.id))
        ).scalar_one()
        stored_spans = (
            await db_session.execute(select(Span).where(Span.trace_id == trace.id))
        ).scalars().all()

        assert stored_trace.tenant_id == tenant_id
        assert stored_trace.api_key_id is None
        assert stored_trace.status == "answered"
        assert stored_trace.refused is False
        assert stored_trace.latency_ms == 30
        assert stored_trace.question_preview == "What is the late fee?"

        assert len(stored_spans) == 2
        by_name = {span.name: span for span in stored_spans}

        assert by_name["search"].duration_ms == 10
        assert by_name["search"].attributes["chunk_ids"] == [
            "11111111-1111-1111-1111-111111111111"
        ]
        assert by_name["search"].attributes["distances"] == [0.12]

        assert by_name["llm"].duration_ms == 20
        assert by_name["llm"].attributes["model"] == "fake-model"
        assert by_name["llm"].attributes["prompt_tokens"] == 11
        assert by_name["llm"].attributes["completion_tokens"] == 7

        assert all("filename" not in span.attributes for span in stored_spans)
        assert all("prompt" not in span.attributes for span in stored_spans)
        assert all("context" not in span.attributes for span in stored_spans)

    async def test_truncates_question_preview(self, db_session, tenants):
        tenant_id, _ = tenants
        question = "a" * 25

        with patch(
            "app.services.tracing.get_settings",
            return_value=_settings(True, 10),
        ):
            trace = await record_trace(
                db_session,
                trace_id=uuid4(),
                tenant_id=tenant_id,
                api_key_id=None,
                status="answered",
                refused=False,
                latency_ms=10,
                question=question,
            )

        assert trace.question_preview == "a" * 10

    async def test_does_not_store_question_preview_when_disabled(self, db_session, tenants):
        tenant_id, _ = tenants

        with patch(
            "app.services.tracing.get_settings",
            return_value=_settings(False, 200),
        ):
            trace = await record_trace(
                db_session,
                trace_id=uuid4(),
                tenant_id=tenant_id,
                api_key_id=None,
                status="answered",
                refused=False,
                latency_ms=10,
                question="secret question",
            )

        assert trace.question_preview is None

    async def test_deleting_trace_cascades_spans(self, db_session, tenants):
        tenant_id, _ = tenants
        trace_id = uuid4()

        trace = await record_trace(
            db_session,
            trace_id=trace_id,
            tenant_id=tenant_id,
            api_key_id=None,
            status="answered",
            refused=False,
            latency_ms=10,
            question=None,
            spans=_spans(),
        )

        await db_session.execute(delete(Trace).where(Trace.id == trace.id))
        await db_session.commit()

        remaining = (
            await db_session.execute(select(Span).where(Span.trace_id == trace_id))
        ).scalars().all()
        assert remaining == []

class TestRecordTraceFailureSafety:
    """Gap 1: record_trace never raises and never touches the caller's session."""

    async def test_returns_none_when_session_setup_raises(self, db_session, tenants):
        tenant_id, _ = tenants

        with patch(
            "app.services.tracing.async_sessionmaker", side_effect=RuntimeError("no engine")
        ):
            result = await record_trace(
                db_session,
                trace_id=uuid4(),
                tenant_id=tenant_id,
                api_key_id=None,
                status="answered",
                refused=False,
                latency_ms=1,
                question=None,
            )

        assert result is None
        stored = (await db_session.execute(select(Trace))).scalars().all()
        assert stored == []

    async def test_returns_none_when_commit_fails(self, db_session, tenants):
        tenant_id, _ = tenants

        fake_session = MagicMock()
        fake_session.add = MagicMock()
        fake_session.flush = AsyncMock()
        fake_session.commit = AsyncMock(
            side_effect=IntegrityError("insert failed", None, Exception("db"))
        )
        fake_session.rollback = AsyncMock()
        fake_session.close = AsyncMock()
        # the real code calls async_sessionmaker(...)() - TWO calls:
        # first it builds a factory, then it calls the factory to get a session
        fake_maker = MagicMock(return_value=fake_session)
        fake_factory = MagicMock(return_value=fake_maker)

        with patch("app.services.tracing.async_sessionmaker", fake_factory):
            result = await record_trace(
                db_session,
                trace_id=uuid4(),
                tenant_id=tenant_id,
                api_key_id=None,
                status="answered",
                refused=False,
                latency_ms=1,
                question=None,
            )

        assert result is None
        fake_session.rollback.assert_awaited_once()
        fake_session.close.assert_awaited_once()
        stored = (await db_session.execute(select(Trace))).scalars().all()
        assert stored == []