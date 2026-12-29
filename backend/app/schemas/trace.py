"""Response/request schemas for trace and feedback endpoints."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class SpanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    started_at: datetime
    duration_ms: int
    status: str
    attributes: dict


class FeedbackOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    trace_id: UUID
    rating: str
    comment: str | None
    created_at: datetime


class FeedbackCreate(BaseModel):
    """Body for POST /v1/feedback."""

    trace_id: UUID
    rating: Literal["up", "down"]
    comment: str | None = Field(default=None, max_length=1000)


class TraceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: str
    refused: bool
    latency_ms: int
    question_preview: str | None
    created_at: datetime


class TraceDetailOut(TraceOut):
    spans: list[SpanOut] = []
    feedback: FeedbackOut | None = None


class TraceListOut(BaseModel):
    items: list[TraceOut]
    total: int
    limit: int
    offset: int