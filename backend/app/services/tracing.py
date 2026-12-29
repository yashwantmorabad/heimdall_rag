from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.models.feedback import Feedback
from app.db.models.span import Span
from app.db.models.trace import Trace


@dataclass(frozen=True)
class SpanData:
    name: str
    started_at: datetime
    duration_ms: int
    status: str
    attributes: dict


def _question_preview(question: str | None) -> str | None:
    if not question:
        return None

    settings = get_settings()
    if not settings.trace_store_question_preview:
        return None

    return question[: settings.trace_question_preview_length]


async def record_trace(
    session: AsyncSession,
    *,
    trace_id: UUID,
    tenant_id: UUID,
    api_key_id: UUID | None,
    status: str,
    refused: bool,
    latency_ms: int,
    question: str | None,
    spans: list[SpanData] | None = None,
) -> Trace:
    trace = Trace(
        id=trace_id,
        tenant_id=tenant_id,
        api_key_id=api_key_id,
        status=status,
        refused=refused,
        latency_ms=latency_ms,
        question_preview=_question_preview(question),
    )
    session.add(trace)

    # Flush trace first so its ID exists before spans reference it
    await session.flush()

    for span_data in spans or []:
        session.add(
            Span(
                trace_id=trace_id,
                tenant_id=tenant_id,
                name=span_data.name,
                started_at=span_data.started_at,
                duration_ms=span_data.duration_ms,
                status=span_data.status,
                attributes=span_data.attributes,
            )
        )

    try:
        await session.commit()
        return trace
    finally:
        # Trace finalization: commit attempted above; session owned by caller
        pass


TRACE_STATUSES = ("answered", "refused", "abstained", "error")


async def list_traces(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[Trace], int]:
    """Tenant-scoped trace list, newest first, with optional status filter."""
    filters = [Trace.tenant_id == tenant_id]
    if status is not None:
        filters.append(Trace.status == status)

    total = (
        await session.execute(select(func.count()).select_from(Trace).where(*filters))
    ).scalar_one()
    traces = (
        await session.execute(
            select(Trace)
            .where(*filters)
            .order_by(Trace.created_at.desc(), Trace.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    return list(traces), total


async def get_trace_detail(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    trace_id: UUID,
) -> tuple[Trace, list[Span], Feedback | None] | None:
    """Trace with its spans and feedback, or None when absent/foreign."""
    trace = (
        await session.execute(
            select(Trace).where(Trace.id == trace_id, Trace.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if trace is None:
        return None

    spans = (
        await session.execute(
            select(Span).where(Span.trace_id == trace_id).order_by(Span.started_at, Span.id)
        )
    ).scalars().all()
    feedback = (
        await session.execute(select(Feedback).where(Feedback.trace_id == trace_id))
    ).scalar_one_or_none()
    return trace, list(spans), feedback


async def purge_old_traces(
    session: AsyncSession,
    *,
    now: datetime,
    retention_days: int,
) -> int:
    """Delete traces created before now - retention_days (spans/feedback cascade).

    `now` is injected so tests can pin the clock.
    """
    cutoff = now - timedelta(days=retention_days)
    result = await session.execute(delete(Trace).where(Trace.created_at < cutoff))
    await session.commit()
    return result.rowcount
