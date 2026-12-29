import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_scope, get_tenant_id, get_api_key, get_session, get_request_id
from app.db.models.api_key import ApiKey
from app.rag.pipeline import answer_question
from app.rag.generation.prompt import count_tokens
from app.rag.generation.llm import OllamaLLM
from app.schemas.query import QueryRequest, QueryResponse, Source, Timings
from app.services.tracing import SpanData, record_trace
from app.core.config import get_settings
from app.services.usage import QuotaExceededError, check_query_quota, record_usage

router = APIRouter()

MAX_QUESTION_LENGTH = 2000  # fallback; can move to settings later


@router.post(
    "/query",
    response_model=QueryResponse,
    dependencies=[Depends(require_scope("query"))],
)
async def query_endpoint(
    request: QueryRequest,
    response: Response,
    request_id: str = Depends(get_request_id),
    tenant_id: UUID = Depends(get_tenant_id),
    api_key: ApiKey = Depends(get_api_key),
    session: AsyncSession = Depends(get_session),
) -> QueryResponse:
    """
    Ask a question and get an answer with sources.

    Requires X-API-Key header with 'query' scope.
    Returns 200 with answer, sources, refusal info, and timings.
    """
    settings = get_settings()
    max_len = getattr(settings, "max_question_length", MAX_QUESTION_LENGTH)

    # Validate question length (422)
    if not request.question or not request.question.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_question", "message": "Question cannot be empty"},
        )
    if len(request.question) > max_len:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_question", "message": f"Question exceeds {max_len} characters"},
        )

    question = request.question.strip()
    trace_id = UUID(request_id)
    started_at = time.perf_counter()
    # Feedback and the dashboard link to the trace via this header (TASK-063)
    response.headers["X-Trace-Id"] = str(trace_id)

    # Quota check: 429 gets NO trace (log entry only from middleware)
    try:
        await check_query_quota(session, tenant_id, settings.monthly_query_quota)
    except QuotaExceededError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "quota_exceeded", "message": str(e)},
        )

    trace_status = "answered"
    refused = False
    spans: list[SpanData] = []
    result = None
    wall_start = datetime.now(timezone.utc)

    try:
        # Run pipeline
        result = await answer_question(tenant_id, question, llm=OllamaLLM())
        refused = result.refused
        if result.refused:
            trace_status = "refused"

        # Build spans; start times derived from pipeline timings.
        # Search span: chunk/document IDs, count, distances (no filenames/prompts/text)
        search_ms = result.timings.get("search_ms", 0)
        spans.append(
            SpanData(
                name="search",
                started_at=wall_start,
                duration_ms=search_ms,
                status="ok",
                attributes={
                    "chunk_ids": [str(c.chunk_id) for c in result.sources if c.chunk_id],
                    "document_ids": [str(c.document_id) for c in result.sources],
                    "count": len(result.sources),
                    "distances": [c.distance for c in result.sources],
                },
            )
        )

        # LLM span: model name, token counts (no prompts/text)
        if not result.refused:
            spans.append(
                SpanData(
                    name="llm",
                    started_at=wall_start + timedelta(milliseconds=search_ms),
                    duration_ms=result.timings.get("llm_ms", 0),
                    status="ok",
                    attributes={
                        "model": settings.llm_model_name,
                        "prompt_tokens": count_tokens(question) + sum(
                            count_tokens(c.context) for c in result.sources
                        ),
                        "completion_tokens": count_tokens(result.answer),
                    },
                )
            )

    except RuntimeError as e:
        trace_status = "error"
        if "Cannot reach Ollama" in str(e) or "timed out" in str(e):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "service_unavailable", "message": "LLM service is temporarily unavailable. Please try again later."},
            ) from e
        raise
    except Exception:
        trace_status = "error"
        raise
    finally:
        # Trace finalization: always record the trace, even on error
        latency_ms = int((time.perf_counter() - started_at) * 1000)
        await record_trace(
            session,
            trace_id=trace_id,
            tenant_id=tenant_id,
            api_key_id=api_key.id,
            status=trace_status,
            refused=refused,
            latency_ms=latency_ms,
            question=question,
            spans=spans,
        )

    # Record usage (only for successful answers/refusals, not errors)
    if trace_status in ("answered", "refused"):
        await record_usage(session, tenant_id, api_key.id, kind="query")

    # Map PipelineResult -> QueryResponse
    sources = [
        Source(filename=src.filename, page=src.page, distance=src.distance)
        for src in result.sources
    ]
    return QueryResponse(
        answer=result.answer,
        sources=sources,
        refused=result.refused,
        refusal_reason=result.refusal_reason,
        top_distance=result.top_distance,
        timings=Timings(**result.timings),
    )