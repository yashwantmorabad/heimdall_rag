"""Tenant isolation tests for /v1/query endpoint."""

import pytest
import pytest_asyncio
from uuid import UUID, uuid4
from httpx import AsyncClient, ASGITransport

from app.main import app
from app.services.keys import create_api_key
from app.rag.ingestion.embedder import fake_embed_chunks
from app.rag.ingestion.chunker import Chunk as ChunkDataclass
from tests.conftest import AsyncTestSessionLocal
from app.db.models.chunk import Chunk as ChunkModel
from app.db.models.document import Document
from app.db.models.tenant import Tenant


TENANT_A = UUID("11111111-1111-1111-1111-111111111111")
TENANT_B = UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest_asyncio.fixture
async def isolation_setup(db_session):
    """Create two tenants with API keys and identical content."""
    # Create tenants
    db_session.add_all([
        Tenant(id=TENANT_A, name="Tenant A"),
        Tenant(id=TENANT_B, name="Tenant B"),
    ])
    await db_session.commit()

    # Create API keys for both tenants with 'query' scope
    key_a, full_key_a = await create_api_key(db_session, TENANT_A, "Tenant A Key", ["query"])
    key_b, full_key_b = await create_api_key(db_session, TENANT_B, "Tenant B Key", ["query"])

    # Create documents
    doc_a = Document(id=uuid4(), tenant_id=TENANT_A, filename="tenant_a.pdf", status="ready")
    doc_b = Document(id=uuid4(), tenant_id=TENANT_B, filename="tenant_b.pdf", status="ready")
    db_session.add_all([doc_a, doc_b])
    await db_session.commit()

    # Identical text for both tenants - tests that tenant filter works, not content
    text = "The library late fee is $1 per day after the due date."
    
    chunks_a = fake_embed_chunks([
        ChunkDataclass(text=text, token_count=20, page_number=1, chunk_index=0)
    ])
    chunks_b = fake_embed_chunks([
        ChunkDataclass(text=text, token_count=20, page_number=1, chunk_index=0)
    ])

    for chunk in chunks_a:
        db_session.add(ChunkModel(
            tenant_id=TENANT_A, document_id=doc_a.id,
            content=chunk.text, chunk_index=chunk.chunk_index,
            page=chunk.page_number, embedding=chunk.embedding,
            embedding_model=chunk.embedding_model,
        ))
    for chunk in chunks_b:
        db_session.add(ChunkModel(
            tenant_id=TENANT_B, document_id=doc_b.id,
            content=chunk.text, chunk_index=chunk.chunk_index,
            page=chunk.page_number, embedding=chunk.embedding,
            embedding_model=chunk.embedding_model,
        ))
    await db_session.commit()

    yield {
        "key_a": full_key_a,
        "key_b": full_key_b,
        "doc_a_id": doc_a.id,
        "doc_b_id": doc_b.id,
    }

    # Cleanup
    async with AsyncTestSessionLocal() as session:
        await session.execute(ChunkModel.__table__.delete())
        await session.execute(Document.__table__.delete())
        await session.execute(Tenant.__table__.delete())
        await session.commit()


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
async def test_tenant_a_query_never_returns_tenant_b_chunks(isolation_setup, client):
    """Tenant A querying for 'late fee' must only get Tenant A's chunk, never Tenant B's."""
    from app.rag.pipeline import PipelineResult
    from app.rag.retrieval.vector_search import RetrievedChunk
    from unittest.mock import patch, AsyncMock

    # Mock answer_question to capture what chunks were retrieved
    captured_chunks = {}
    
    async def mock_answer_question(tenant_id, question, top_k=20, llm=None):
        from app.rag.retrieval.vector_search import search_chunks
        chunks = await search_chunks(tenant_id, question, top_k, session_factory=lambda: AsyncTestSessionLocal())
        captured_chunks[tenant_id] = chunks
        
        # Return a mock result
        if not chunks:
            return PipelineResult(
                answer="No relevant chunks found.",
                sources=[],
                refused=False,
                refusal_reason=None,
                top_distance=None,
                timings={"search_ms": 10, "llm_ms": 0, "total_ms": 10}
            )
        
        top1_distance = chunks[0].distance
        if top1_distance > 0.42:
            return PipelineResult(
                answer="I couldn't find enough information.",
                sources=[chunks[0]],
                refused=True,
                refusal_reason="guardrail",
                top_distance=top1_distance,
                timings={"search_ms": 10, "llm_ms": 0, "total_ms": 10}
            )
        
        # Use fake LLM to generate answer
        from app.rag.generation.prompt import generate_answer
        from app.rag.generation.llm import FakeLLM
        fake_llm = FakeLLM(responses="The late fee is $1 per day [1].")
        result = await generate_answer(question, chunks, fake_llm)
        return PipelineResult(
            answer=result.answer,
            sources=result.sources,
            refused=False,
            refusal_reason=None,
            top_distance=top1_distance,
            timings={"search_ms": 10, "llm_ms": 100, "total_ms": 110}
        )

    with patch("app.api.v1.query.answer_question", side_effect=mock_answer_question):
        # Tenant A queries
        response_a = await client.post(
            "/v1/query",
            json={"question": "What is the library late fee?"},
            headers={"X-API-Key": isolation_setup["key_a"]}
        )
        assert response_a.status_code == 200
        
        # Verify only Tenant A's chunks were retrieved
        tenant_a_chunks = captured_chunks.get(TENANT_A, [])
        assert len(tenant_a_chunks) == 1
        assert tenant_a_chunks[0].document_id == isolation_setup["doc_a_id"]
        
        # Verify no Tenant B chunks leaked
        for chunk in tenant_a_chunks:
            assert chunk.document_id != isolation_setup["doc_b_id"]


@pytest.mark.asyncio
async def test_tenant_b_query_never_returns_tenant_a_chunks(isolation_setup, client):
    """Tenant B querying for 'late fee' must only get Tenant B's chunk, never Tenant A's."""
    from app.rag.pipeline import PipelineResult
    from app.rag.retrieval.vector_search import RetrievedChunk
    from unittest.mock import patch, AsyncMock

    captured_chunks = {}
    
    async def mock_answer_question(tenant_id, question, top_k=20, llm=None):
        from app.rag.retrieval.vector_search import search_chunks
        chunks = await search_chunks(tenant_id, question, top_k, session_factory=lambda: AsyncTestSessionLocal())
        captured_chunks[tenant_id] = chunks
        
        if not chunks:
            return PipelineResult(
                answer="No relevant chunks found.",
                sources=[],
                refused=False,
                refusal_reason=None,
                top_distance=None,
                timings={"search_ms": 10, "llm_ms": 0, "total_ms": 10}
            )
        
        top1_distance = chunks[0].distance
        if top1_distance > 0.42:
            return PipelineResult(
                answer="I couldn't find enough information.",
                sources=[chunks[0]],
                refused=True,
                refusal_reason="guardrail",
                top_distance=top1_distance,
                timings={"search_ms": 10, "llm_ms": 0, "total_ms": 10}
            )
        
        from app.rag.generation.prompt import generate_answer
        from app.rag.generation.llm import FakeLLM
        fake_llm = FakeLLM(responses="The late fee is $1 per day [1].")
        result = await generate_answer(question, chunks, fake_llm)
        return PipelineResult(
            answer=result.answer,
            sources=result.sources,
            refused=False,
            refusal_reason=None,
            top_distance=top1_distance,
            timings={"search_ms": 10, "llm_ms": 100, "total_ms": 110}
        )

    with patch("app.api.v1.query.answer_question", side_effect=mock_answer_question):
        # Tenant B queries
        response_b = await client.post(
            "/v1/query",
            json={"question": "What is the library late fee?"},
            headers={"X-API-Key": isolation_setup["key_b"]}
        )
        assert response_b.status_code == 200
        
        # Verify only Tenant B's chunks were retrieved
        tenant_b_chunks = captured_chunks.get(TENANT_B, [])
        assert len(tenant_b_chunks) == 1
        assert tenant_b_chunks[0].document_id == isolation_setup["doc_b_id"]
        
        # Verify no Tenant A chunks leaked
        for chunk in tenant_b_chunks:
            assert chunk.document_id != isolation_setup["doc_a_id"]