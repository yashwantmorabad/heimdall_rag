from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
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