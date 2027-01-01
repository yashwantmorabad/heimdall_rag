from typing import Optional
from pydantic import BaseModel, Field

class Source(BaseModel):
    filename: str
    page: Optional[int] = None
    distance: float

class Timings(BaseModel):
    embed_ms: int = 0
    search_ms: int
    llm_ms: int
    total_ms: int

class QueryRequest(BaseModel):
    question: str = Field(..., description="Question to ask")

class QueryResponse(BaseModel):
    """Response body for POST /v1/query."""
    answer: str
    sources: list[Source] = []
    refused: bool
    refusal_reason: Optional[str] = None
    top_distance: Optional[float] = None
    timings: Timings