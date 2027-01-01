"""Feedback endpoint: one rating per trace, tenant-scoped."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_tenant_id, get_session, require_scope
from app.schemas.trace import FeedbackCreate, FeedbackOut
from app.services.feedback import (
    FeedbackAlreadyExistsError,
    TraceNotFoundError,
    create_feedback,
)

router = APIRouter(dependencies=[Depends(require_scope("query"))])


@router.post("/feedback", status_code=201, response_model=FeedbackOut)
async def create_feedback_endpoint(
    body: FeedbackCreate,
    tenant_id: UUID = Depends(get_tenant_id),
    session: AsyncSession = Depends(get_session),
) -> FeedbackOut:
    """Rate a trace (up/down, optional comment). One feedback per trace."""
    try:
        feedback = await create_feedback(
            session,
            tenant_id=tenant_id,
            trace_id=body.trace_id,
            rating=body.rating,
            comment=body.comment,
        )
    except TraceNotFoundError:
        # Same 404 for missing and foreign traces: never leak existence.
        raise HTTPException(
            status_code=404,
            detail={"code": "trace_not_found", "message": "Trace not found"},
        )
    except FeedbackAlreadyExistsError:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "feedback_exists",
                "message": "Feedback already exists for this trace",
            },
        )
    return FeedbackOut.model_validate(feedback)