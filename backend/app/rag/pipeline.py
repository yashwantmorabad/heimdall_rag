"""Shared RAG pipeline: answer a question for a tenant.

Used by both CLI and API endpoint.
"""

import time
from uuid import UUID
from dataclasses import dataclass
from typing import Optional

import asyncio

from app.rag.retrieval.vector_search import search_chunks
from app.rag.ingestion.embedder import embed_queries
from app.rag.generation.prompt import generate_answer
from app.rag.generation.llm import OllamaLLM, LLM
from app.core.config import get_settings


@dataclass(frozen=True)
class PipelineResult:
    """Result of the RAG pipeline."""
    answer: str
    sources: list  # List of RetrievedChunk (cited sources)
    refused: bool
    refusal_reason: Optional[str]
    top_distance: Optional[float]
    timings: dict  # {"search_ms": int, "llm_ms": int, "total_ms": int}


async def answer_question(
    tenant_id: UUID,
    question: str,
    top_k: int = 20,
    llm: Optional[LLM] = None,
) -> PipelineResult:
    """
    Run the full RAG pipeline for a question.

    Args:
        tenant_id: Tenant UUID (comes from authenticated API key).
        question: User's question.
        top_k: Number of chunks to retrieve.
        llm: LLM instance (OllamaLLM for production, FakeLLM for tests).
             Defaults to OllamaLLM.

    Returns:
        PipelineResult with answer, sources, refusal info, and timings.
    """
    settings = get_settings()
    llm = llm or OllamaLLM()
    timings = {}

    # Step 1a: Embed the question (timed separately for the embed span)
    t0 = time.perf_counter()
    question_embedding = (await asyncio.to_thread(embed_queries, [question]))[0]
    timings["embed_ms"] = int((time.perf_counter() - t0) * 1000)

    # Step 1b: Vector search (tenant-scoped inside SQL; embedding precomputed)
    t1 = time.perf_counter()
    chunks = await search_chunks(tenant_id, question, top_k, question_embedding=question_embedding)
    timings["search_ms"] = int((time.perf_counter() - t1) * 1000)

    if not chunks:
        # Nothing indexed at all: refuse without calling the LLM.
        return PipelineResult(
            answer="No relevant chunks found for the question.",
            sources=[],
            refused=True,
            refusal_reason="no_documents",
            top_distance=None,
            timings={
                "embed_ms": timings["embed_ms"],
                "search_ms": timings["search_ms"],
                "llm_ms": 0,
                "total_ms": timings["embed_ms"] + timings["search_ms"],
            },
        )

    # Step 1.5: Guardrail — check top-1 distance against threshold
    top1_distance = chunks[0].distance
    if top1_distance > settings.max_distance_threshold:
        # Refusal: normal successful response, clearly marked
        return PipelineResult(
            answer="I couldn't find enough information.",
            sources=[chunks[0]],  # Include closest source for debugging
            refused=True,
            refusal_reason="guardrail",
            top_distance=top1_distance,
            timings={
                "embed_ms": timings["embed_ms"],
                "search_ms": timings["search_ms"],
                "llm_ms": 0,
                "total_ms": timings["embed_ms"] + timings["search_ms"],
            },
        )

    # Step 2: Build prompt + call LLM
    t1 = time.perf_counter()
    result = await generate_answer(question, chunks, llm)
    timings["llm_ms"] = int((time.perf_counter() - t1) * 1000)

    return PipelineResult(
        answer=result.answer,
        sources=result.sources,
        refused=False,
        refusal_reason=None,
        top_distance=top1_distance,
        timings={
            "embed_ms": timings["embed_ms"],
            "search_ms": timings["search_ms"],
            "llm_ms": timings["llm_ms"],
            "total_ms": timings["embed_ms"] + timings["search_ms"] + timings["llm_ms"],
        },
    )