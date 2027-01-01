from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.models.feedback import Feedback
from app.db.models.span import Span
from app.db.models.trace import Trace

logger = get_logger("heimdall.trace")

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
    refusal_reason: str | None = None,
    spans: list[SpanData] | None = None,
) -> Trace | None:
    """Write the trace on its OWN session/transaction.

    Never raises: a tracing failure must not change the response
    (ARCHITECTURE §11). Returns the stored Trace, or None when tracing
    failed (logged with safe metadata only).

    `session` is used only to find the right engine, so tests keep
    writing to the test database.
    """
    try:
        engine = (await session.connection()).engine
        trace_session = async_sessionmaker(engine, expire_on_commit=False)()
    except Exception:
        logger.warning(
            "trace session setup failed",
            extra={"event": "trace_failed", "trace_id": str(trace_id), "stage": "session"},
        )
        return None

    try:
        trace = Trace(
            id=trace_id,
            tenant_id=tenant_id,
            api_key_id=api_key_id,
            status=status,
            refused=refused,
            latency_ms=latency_ms,
            question_preview=_question_preview(question),
            refusal_reason=refusal_reason,
        )
        trace_session.add(trace)

        # Flush trace first so its ID exists before spans reference it
        await trace_session.flush()

        for span_data in spans or []:
            trace_session.add(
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

        await trace_session.commit()
        return trace
    
    except Exception:
        await trace_session.rollback()
        logger.warning(
            "trace recording failed",
            extra={"event": "trace_failed", "trace_id": str(trace_id), "stage": "write"},
        )
        return None
    finally:
        try:
            await trace_session.close()
        except Exception:
            logger.warning(
                "trace session close failed",
                extra={"event": "trace_failed", "trace_id": str(trace_id), "stage": "close"},
            )


TRACE_STATUSES = ("answered", "refused", "abstained", "error")


async def list_traces(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    status: str | None = None,
    refused: bool | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    min_latency_ms: int | None = None,
    has_negative_feedback: bool | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[Trace], int]:
    """Tenant-scoped trace list, newest first, with optional filters.

    has_negative_feedback keeps only traces that have at least one
    feedback row rated "down" (SQL EXISTS: "does such a row exist
    for this trace? yes -> keep it").
    """
    filters = [Trace.tenant_id == tenant_id]
    if status is not None:
        filters.append(Trace.status == status)
    if refused is not None:
        filters.append(Trace.refused == refused)
    if created_after is not None:
        filters.append(Trace.created_at >= created_after)
    if created_before is not None:
        filters.append(Trace.created_at <= created_before)
    if min_latency_ms is not None:
        filters.append(Trace.latency_ms >= min_latency_ms)
    if has_negative_feedback:
        filters.append(
            exists(
                select(Feedback.id).where(
                    Feedback.trace_id == Trace.id, Feedback.rating == "down"
                )
            )
        )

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
