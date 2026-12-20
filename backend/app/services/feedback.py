from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.feedback import Feedback
from app.db.models.trace import Trace

MAX_COMMENT_LENGTH = 1000
VALID_RATINGS = {"up", "down"}

class TraceNotFoundError(Exception):
    "The trace does not exist for this tenant."

class FeedbackAlreadyExistsError(Exception):
    "This trace already has feedback."

FeedbackAlreadyExists = FeedbackAlreadyExistsError

async def create_feedback(
    session: AsyncSession,
    *,
    tenant_id:UUID,
    trace_id: UUID,
    rating: str,
    comment: str | None = None,
) -> Feedback:
    if rating not in VALID_RATINGS:
        raise ValueError("Rating must be 'up' or 'down'.")
    
    if comment is not None:
        comment = comment.strip()
        if not comment:
            comment = None
        if comment is not None and len(comment) > MAX_COMMENT_LENGTH:
            raise ValueError(f"Comment exceeds {MAX_COMMENT_LENGTH} characters.")

    trace_id_row = await session.execute(
        select(Trace.id).where(
            Trace.id == trace_id,
            Trace.tenant_id == tenant_id,
        )
    )
    if trace_id_row.scalar_one_or_none() is None:
        raise TraceNotFoundError("Trace not found.")

    feedback = Feedback(
        trace_id=trace_id,
        tenant_id=tenant_id,
        rating=rating,
        comment=comment,
    )
    session.add(feedback)

    try:
        await session.commit()
    except IntegrityError as e:
        await session.rollback()
        raise FeedbackAlreadyExistsError("Feedback already exists for this trace.") from e

    await session.refresh(feedback)
    return feedback