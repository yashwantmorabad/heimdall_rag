"""Trace list/detail endpoints (read-only observability, tenant-scoped)."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_tenant_id, get_session
from app.schemas.trace import FeedbackOut, SpanOut, TraceDetailOut, TraceListOut, TraceOut
from app.services.tracing import TRACE_STATUSES, get_trace_detail, list_traces

router = APIRouter()


@router.get("/traces", response_model=TraceListOut)
async def list_traces_endpoint(
    trace_status: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    tenant_id: UUID = Depends(get_tenant_id),
    session: AsyncSession = Depends(get_session),
) -> TraceListOut:
    """List this tenant's traces, newest first. Filter by status; paginate with limit/offset."""
    if trace_status is not None and trace_status not in TRACE_STATUSES:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_status",
                "message": f"status must be one of: {', '.join(TRACE_STATUSES)}",
            },
        )

    traces, total = await list_traces(
        session, tenant_id=tenant_id, status=trace_status, limit=limit, offset=offset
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