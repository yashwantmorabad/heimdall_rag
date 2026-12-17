from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_scope, get_tenant_id, get_api_key, get_session
from app.db.models.api_key import ApiKey
from app.rag.pipeline import answer_question
from app.rag.generation.llm import OllamaLLM
from app.schemas.query import QueryRequest, QueryResponse, Source, Timings
from app.core.config import get_settings
from app.services.usage import QuotaExceededError, check_query_quota, record_usage

router = APIRouter()

# local development only until rate limits exist (Phase 2)

MAX_QUESTION_LENGTH = 2000  # fallback; can move to settings later


@router.post(
    "/query",
    response_model=QueryResponse,
    dependencies=[Depends(require_scope("query"))],
)
async def query_endpoint(
    request: QueryRequest,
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
    try:
        await check_query_quota(session, tenant_id, settings.monthly_query_quota)
    except QuotaExceededError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "quota_exceeded", "message": str(e)},
        )
    # Run pipeline
    try:
        result = await answer_question(tenant_id, request.question.strip(), llm=OllamaLLM())
    except RuntimeError as e:
        if "Cannot reach Ollama" in str(e) or "timed out" in str(e):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "service_unavailable", "message": "LLM service is temporarily unavailable. Please try again later."},
            ) from e
        raise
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