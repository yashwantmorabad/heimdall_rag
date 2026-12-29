"""Unit tests for trace retention purge (Piece 6). Injected clock."""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models.feedback import Feedback
from app.db.models.span import Span
from app.db.models.tenant import Tenant
from app.services.tracing import SpanData, purge_old_traces, record_trace

TENANT_A = UUID("cccccccc-0000-0000-0000-000000000001")
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
RETENTION_DAYS = 30


@pytest.fixture
async def tenants(db_session):
    await db_session.execute(
        pg_insert(Tenant).values(id=TENANT_A, name="retention-tenant")
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()
    return TENANT_A, None


class TestPurgeOldTraces:
    async def test_purges_only_traces_older_than_cutoff(self, db_session, tenants):
        from app.db.models.trace import Trace

        tenant_id, _ = tenants
        old_created = NOW - timedelta(days=RETENTION_DAYS + 1)
        fresh_created = NOW - timedelta(days=1)

        old_trace = Trace(
            id=uuid4(), tenant_id=tenant_id, api_key_id=None, status="answered",
            refused=False, latency_ms=10, question_preview=None, created_at=old_created,
        )
        fresh_trace = Trace(
            id=uuid4(), tenant_id=tenant_id, api_key_id=None, status="answered",
            refused=False, latency_ms=10, question_preview=None, created_at=fresh_created,
        )
        db_session.add_all([old_trace, fresh_trace])
        await db_session.commit()

        deleted = await purge_old_traces(db_session, now=NOW, retention_days=RETENTION_DAYS)

        assert deleted == 1
        remaining_ids = set(
            (await db_session.execute(select(Trace.id))).scalars().all()
        )
        assert remaining_ids == {fresh_trace.id}

    async def test_trace_exactly_at_cutoff_survives(self, db_session, tenants):
        from app.db.models.trace import Trace

        tenant_id, _ = tenants
        boundary = Trace(
            id=uuid4(), tenant_id=tenant_id, api_key_id=None, status="answered",
            refused=False, latency_ms=10, question_preview=None,
            created_at=NOW - timedelta(days=RETENTION_DAYS),
        )
        db_session.add(boundary)
        await db_session.commit()

        deleted = await purge_old_traces(db_session, now=NOW, retention_days=RETENTION_DAYS)

        assert deleted == 0
        assert (await db_session.execute(select(Trace))).scalars().all() != []

    async def test_purge_cascades_spans_and_feedback(self, db_session, tenants):
        from app.db.models.trace import Trace

        tenant_id, _ = tenants
        old_created = NOW - timedelta(days=RETENTION_DAYS + 5)
        from datetime import datetime as dt

        trace = await record_trace(
            db_session,
            trace_id=uuid4(),
            tenant_id=tenant_id,
            api_key_id=None,
            status="answered",
            refused=False,
            latency_ms=10,
            question=None,
            spans=[
                SpanData(
                    name="search",
                    started_at=dt(2026, 11, 1, tzinfo=timezone.utc),
                    duration_ms=5,
                    status="ok",
                    attributes={"count": 1},
                )
            ],
        )
        # Age the trace beyond retention
        await db_session.execute(
            Trace.__table__.update()
            .where(Trace.id == trace.id)
            .values(created_at=old_created)
        )
        await db_session.commit()

        await purge_old_traces(db_session, now=NOW, retention_days=RETENTION_DAYS)

        assert (await db_session.execute(select(Span))).scalars().all() == []
        assert (await db_session.execute(select(Feedback))).scalars().all() == []
        assert (await db_session.execute(select(Trace))).scalars().all() == []

    async def test_zero_deleted_returns_zero(self, db_session, tenants):
        deleted = await purge_old_traces(db_session, now=NOW, retention_days=RETENTION_DAYS)
        assert deleted == 0
