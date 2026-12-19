from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models.feedback import Feedback
from app.db.models.tenant import Tenant
from app.services.feedback import (
    FeedbackAlreadyExists,
    TraceNotFoundError,
    create_feedback,
)
from app.services.tracing import record_trace

TENANT_A = UUID("aaaaaaaa-0000-0000-0000-000000000001")
TENANT_B = UUID("bbbbbbbb-0000-0000-0000-000000000002")

@pytest.fixture
async def tenants(db_session):
    """Create two tenants for feedback isolation tests."""
    await db_session.execute(
        pg_insert(Tenant).values(
            [
                {"id": TENANT_A, "name": "feedback-tenant-a"},
                {"id": TENANT_B, "name": "feedback-tenant-b"},
            ]
        ).on_conflict_do_nothing(index_elements=["id"])
    )
    await db_session.commit()
    return TENANT_A, TENANT_B


async def _make_trace(db_session, tenant_id: UUID):
    return await record_trace(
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

class TestCreateFeedback:
    async def test_creates_feedback(self, db_session, tenants):
        tenant_id, _ = tenants
        trace = await _make_trace(db_session, tenant_id)

        feedback = await create_feedback(
            db_session,
            tenant_id=tenant_id,
            trace_id=trace.id,
            rating="up",
            comment="Helpful answer",
        )

        assert feedback.trace_id == trace.id
        assert feedback.tenant_id == tenant_id
        assert feedback.rating == "up"
        assert feedback.comment == "Helpful answer"

    async def test_empty_comment_becomes_null(self, db_session, tenants):
        tenant_id, _ = tenants
        trace = await _make_trace(db_session, tenant_id)

        feedback = await create_feedback(
            db_session,
            tenant_id=tenant_id,
            trace_id=trace.id,
            rating="down",
            comment="   ",
        )

        assert feedback.comment is None

    async def test_duplicate_feedback_is_rejected(self, db_session, tenants):
        tenant_id, _ = tenants
        trace = await _make_trace(db_session, tenant_id)

        await create_feedback(
            db_session,
            tenant_id=tenant_id,
            trace_id=trace.id,
            rating="up",
            comment=None,
        )

        with pytest.raises(FeedbackAlreadyExists):
            await create_feedback(
                db_session,
                tenant_id=tenant_id,
                trace_id=trace.id,
                rating="down",
                comment=None,
            )

    async def test_other_tenants_trace_returns_not_found(self, db_session, tenants):
        tenant_a, tenant_b = tenants
        trace = await _make_trace(db_session, tenant_a)

        with pytest.raises(TraceNotFoundError):
            await create_feedback(
                db_session,
                tenant_id=tenant_b,
                trace_id=trace.id,
                rating="up",
                comment=None,
            )

    async def test_rejects_comment_over_limit(self, db_session, tenants):
        tenant_id, _ = tenants
        trace = await _make_trace(db_session, tenant_id)

        with pytest.raises(ValueError, match="Comment exceeds"):
            await create_feedback(
                db_session,
                tenant_id=tenant_id,
                trace_id=trace.id,
                rating="up",
                comment="x" * 1001,
            )

    async def test_rejects_invalid_rating(self, db_session, tenants):
        tenant_id, _ = tenants
        trace = await _make_trace(db_session, tenant_id)

        with pytest.raises(ValueError, match="Rating must be"):
            await create_feedback(
                db_session,
                tenant_id=tenant_id,
                trace_id=trace.id,
                rating="sideways",
                comment=None,
            )