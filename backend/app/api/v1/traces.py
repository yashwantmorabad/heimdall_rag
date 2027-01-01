"""Trace list/detail endpoints (admin scope: traces hold question previews)."""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_tenant_id, get_session, require_scope
from app.core.config import get_settings
from app.schemas.trace import FeedbackOut, SpanOut, TraceDetailOut, TraceListOut, TraceOut
from app.services.tracing import TRACE_STATUSES, get_trace_detail, list_traces

router = APIRouter(dependencies=[Depends(require_scope("admin"))])


@router.get("/traces", response_model=TraceListOut)
async def list_traces_endpoint(
    trace_status: str | None = Query(default=None, alias="status"),
    refused: bool | None = Query(default=None),
    date_from: datetime | None = Query(default=None, alias="from"),
    date_to: datetime | None = Query(default=None, alias="to"),
    min_latency_ms: int | None = Query(default=None, ge=0),
    has_negative_feedback: bool | None = Query(default=None, alias="has-negative-feedback"),
    limit: int = Query(default=50, ge=1),
    offset: int = Query(default=0, ge=0),
    tenant_id: UUID = Depends(get_tenant_id),
    session: AsyncSession = Depends(get_session),
) -> TraceListOut:
    """List this tenant's traces, newest first. Filters + limit/offset pagination."""
    settings = get_settings()
    if trace_status is not None and trace_status not in TRACE_STATUSES:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_status",
                "message": f"status must be one of: {', '.join(TRACE_STATUSES)}",
            },
        )
    if limit > settings.trace_max_page_size:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "limit_too_large",
                "message": f"limit cannot exceed {settings.trace_max_page_size}",
            },
        )
    # A naive datetime (no timezone) is treated as UTC
    if date_from is not None and date_from.tzinfo is None:
        date_from = date_from.replace(tzinfo=timezone.utc)
    if date_to is not None and date_to.tzinfo is None:
        date_to = date_to.replace(tzinfo=timezone.utc)
    if date_from is not None and date_to is not None and date_from > date_to:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_range", "message": "'from' must be before 'to'"},
        )

    traces, total = await list_traces(
        session,
        tenant_id=tenant_id,
        status=trace_status,
        refused=refused,
        created_after=date_from,
        created_before=date_to,
        min_latency_ms=min_latency_ms,
        has_negative_feedback=has_negative_feedback,
        limit=limit,
        offset=offset,
    )
    return TraceListOut(
        items=[TraceOut.model_validate(t) for t in traces],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/traces/{trace_id}", response_model=TraceDetailOut)
async def get_trace_endpoint(
    trace_id: UUID,
    tenant_id: UUID = Depends(get_tenant_id),
    session: AsyncSession = Depends(get_session),
) -> TraceDetailOut:
    """Full detail for one trace: spans and feedback. Foreign tenants get 404."""
    detail = await get_trace_detail(session, tenant_id=tenant_id, trace_id=trace_id)
    if detail is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "trace_not_found", "message": "Trace not found"},
        )
    trace, spans, feedback = detail
    return TraceDetailOut(
        **TraceOut.model_validate(trace).model_dump(),
        spans=[SpanOut.model_validate(s) for s in spans],
        feedback=FeedbackOut.model_validate(feedback) if feedback else None,
    )
