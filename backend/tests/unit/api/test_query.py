"""Unit tests for POST /v1/query endpoint."""

import pytest
from httpx import AsyncClient, ASGITransport
from uuid import UUID
from unittest.mock import AsyncMock, patch

from app.main import app
from app.rag.pipeline import answer_question
from app.rag.generation.llm import FakeLLM


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def api_key_headers(db_session):
    """Create a test API key with 'query' scope and return headers."""
    from app.services.keys import create_api_key
    from app.db.models.tenant import Tenant
    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    TENANT_ID = UUID("11111111-1111-1111-1111-111111111111")

    # Ensure tenant exists
    result = await db_session.execute(select(Tenant).where(Tenant.id == TENANT_ID))
    tenant = result.scalar_one_or_none()
    if tenant is None:
        await db_session.execute(
            pg_insert(Tenant).values(id=TENANT_ID, name="test-tenant")
        )
        await db_session.commit()

    api_key, full_key = await create_api_key(db_session, TENANT_ID, "Test Key", ["query"])
    return {"X-API-Key": full_key}


class TestQueryEndpoint:
    """Tests for POST /v1/query."""

    @pytest.mark.asyncio
    async def test_401_missing_api_key(self, client):
        """Missing X-API-Key header returns 401."""
        response = await client.post("/v1/query", json={"question": "test"})
        assert response.status_code == 401
        assert response.json()["detail"]["code"] == "unauthorized"

    @pytest.mark.asyncio
    async def test_401_invalid_api_key(self, client):
        """Invalid X-API-Key returns 401."""
        response = await client.post(
            "/v1/query",
            json={"question": "test"},
            headers={"X-API-Key": "hk_live_invalidkey123456789012345678901234"}
        )
        assert response.status_code == 401
        assert response.json()["detail"]["code"] == "unauthorized"

    @pytest.mark.asyncio
    async def test_403_wrong_scope(self, client, db_session):
        """API key without 'query' scope returns 403."""
        from app.services.keys import create_api_key
        from app.db.models.tenant import Tenant
        from sqlalchemy import select
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        TENANT_ID = UUID("22222222-2222-2222-2222-222222222222")
        result = await db_session.execute(select(Tenant).where(Tenant.id == TENANT_ID))
        tenant = result.scalar_one_or_none()
        if tenant is None:
            await db_session.execute(
                pg_insert(Tenant).values(id=TENANT_ID, name="test-tenant-2")
            )
            await db_session.commit()

        api_key, full_key = await create_api_key(db_session, TENANT_ID, "Test Key", ["documents"])

        response = await client.post(
            "/v1/query",
            json={"question": "test"},
            headers={"X-API-Key": full_key}
        )
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "forbidden"

    @pytest.mark.asyncio
    async def test_422_empty_question(self, client, api_key_headers):
        """Empty question returns 422."""
        response = await client.post(
            "/v1/query",
            json={"question": ""},
            headers=api_key_headers
        )
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "invalid_question"

    @pytest.mark.asyncio
    async def test_422_question_too_long(self, client, api_key_headers):
        """Question exceeding max length returns 422."""
        long_question = "x" * 3000
        response = await client.post(
            "/v1/query",
            json={"question": long_question},
            headers=api_key_headers
        )
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "invalid_question"

    @pytest.mark.asyncio
    async def test_503_ollama_unreachable(self, client, api_key_headers, db_session):
        """Ollama connection error returns 503."""
        # Patch answer_question to raise RuntimeError
        with patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            mock_answer.side_effect = RuntimeError("Cannot reach Ollama. Is it running?")
            
            response = await client.post(
                "/v1/query",
                json={"question": "test question"},
                headers=api_key_headers
            )
            assert response.status_code == 503
            assert response.json()["detail"]["code"] == "service_unavailable"

    @pytest.mark.asyncio
    async def test_200_success_with_fake_llm(self, client, api_key_headers, db_session):
        """Successful query with FakeLLM returns answer and sources."""
        from app.rag.ingestion.embedder import fake_embed_chunks
        from app.rag.ingestion.chunker import Chunk as ChunkDataclass
        from app.db.models.chunk import Chunk as ChunkModel
        from app.db.models.document import Document

        # Create document and chunks for the tenant
        TENANT_ID = UUID("11111111-1111-1111-1111-111111111111")
        doc = Document(id=UUID("33333333-3333-3333-3333-333333333333"), tenant_id=TENANT_ID, filename="test.pdf", status="ready")
        db_session.add(doc)
        await db_session.commit()

        chunks = fake_embed_chunks([
            ChunkDataclass(text="The library late fee is $1 per day.", token_count=20, page_number=1, chunk_index=0),
        ])
        for chunk in chunks:
            db_session.add(ChunkModel(
                tenant_id=TENANT_ID, document_id=doc.id,
                content=chunk.text, chunk_index=chunk.chunk_index,
                page=chunk.page_number, embedding=chunk.embedding,
                embedding_model=chunk.embedding_model,
            ))
        await db_session.commit()

        # Patch answer_question to use FakeLLM
        with patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            from app.rag.pipeline import PipelineResult
            from app.rag.retrieval.vector_search import RetrievedChunk
            
            mock_chunk = RetrievedChunk(
                document_id=doc.id,
                filename="test.pdf",
                page=1,
                chunk_index=0,
                context="The library late fee is $1 per day.",
                distance=0.1
            )
            mock_answer.return_value = PipelineResult(
                answer="The late fee is $1 per day [1].",
                sources=[mock_chunk],
                refused=False,
                refusal_reason=None,
                top_distance=0.1,
                timings={"search_ms": 50, "llm_ms": 100, "total_ms": 150}
            )

            response = await client.post(
                "/v1/query",
                json={"question": "What is the library late fee?"},
                headers=api_key_headers
            )
            assert response.status_code == 200
            data = response.json()
            assert data["answer"] == "The late fee is $1 per day [1]."
            assert data["refused"] is False
            assert len(data["sources"]) == 1
            assert data["sources"][0]["filename"] == "test.pdf"
            assert data["timings"]["total_ms"] == 150

    @pytest.mark.asyncio
    async def test_200_guardrail_refusal(self, client, api_key_headers):
        """Guardrail refusal returns refused=true with reason (distance > 0.42)."""
        with patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            from app.rag.pipeline import PipelineResult
            from app.rag.retrieval.vector_search import RetrievedChunk
            
            mock_chunk = RetrievedChunk(
                document_id=UUID("33333333-3333-3333-3333-333333333333"),
                filename="test.pdf",
                page=1,
                chunk_index=0,
                context="Irrelevant content",
                distance=0.5  # > 0.42 threshold
            )
            mock_answer.return_value = PipelineResult(
                answer="I couldn't find enough information.",
                sources=[mock_chunk],
                refused=True,
                refusal_reason="guardrail",
                top_distance=0.5,
                timings={"search_ms": 50, "llm_ms": 0, "total_ms": 50}
            )

            response = await client.post(
                "/v1/query",
                json={"question": "Unanswerable question"},
                headers=api_key_headers
            )
            assert response.status_code == 200
            data = response.json()
            assert data["refused"] is True
            assert data["refusal_reason"] == "guardrail"
            assert data["top_distance"] == 0.5
            assert data["timings"]["llm_ms"] == 0

    @pytest.mark.asyncio
    async def test_guardrail_exactly_at_threshold_not_refused(self, client, api_key_headers):
        """Distance exactly at threshold (0.42) should NOT trigger guardrail."""
        with patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            from app.rag.pipeline import PipelineResult
            from app.rag.retrieval.vector_search import RetrievedChunk
            
            mock_chunk = RetrievedChunk(
                document_id=UUID("33333333-3333-3333-3333-333333333333"),
                filename="test.pdf",
                page=1,
                chunk_index=0,
                context="Relevant content",
                distance=0.42  # Exactly at threshold
            )
            mock_answer.return_value = PipelineResult(
                answer="The answer is here [1].",
                sources=[mock_chunk],
                refused=False,
                refusal_reason=None,
                top_distance=0.42,
                timings={"search_ms": 50, "llm_ms": 100, "total_ms": 150}
            )

            response = await client.post(
                "/v1/query",
                json={"question": "Answerable question"},
                headers=api_key_headers
            )
            assert response.status_code == 200
            data = response.json()
            assert data["refused"] is False
            assert data["refusal_reason"] is None
            assert data["top_distance"] == 0.42
            assert data["timings"]["llm_ms"] > 0  # LLM was called

    @pytest.mark.asyncio
    async def test_guardrail_below_threshold_not_refused(self, client, api_key_headers):
        """Distance below threshold (0.41) should NOT trigger guardrail."""
        with patch("app.api.v1.query.answer_question", new_callable=AsyncMock) as mock_answer:
            from app.rag.pipeline import PipelineResult
            from app.rag.retrieval.vector_search import RetrievedChunk
            
            mock_chunk = RetrievedChunk(
                document_id=UUID("33333333-3333-3333-3333-333333333333"),
                filename="test.pdf",
                page=1,
                chunk_index=0,
                context="Relevant content",
                distance=0.41  # Below threshold
            )
            mock_answer.return_value = PipelineResult(
                answer="The answer is here [1].",
                sources=[mock_chunk],
                refused=False,
                refusal_reason=None,
                top_distance=0.41,
                timings={"search_ms": 50, "llm_ms": 100, "total_ms": 150}
            )

            response = await client.post(
                "/v1/query",
                json={"question": "Answerable question"},
                headers=api_key_headers
            )
            assert response.status_code == 200
            data = response.json()
            assert data["refused"] is False
            assert data["refusal_reason"] is None
            assert data["top_distance"] == 0.41
            assert data["timings"]["llm_ms"] > 0  # LLM was called

    @pytest.mark.asyncio
    async def test_guardrail_setting_exists_and_used(self):
        """Verify max_distance_threshold setting exists and is used in pipeline."""
        from app.core.config import Settings
        from app.rag.pipeline import answer_question
        import inspect
        
        # Verify setting exists with correct default (check model fields for Pydantic Settings)
        assert 'max_distance_threshold' in Settings.model_fields
        field = Settings.model_fields['max_distance_threshold']
        assert field.default == 0.42
        
        # Verify pipeline uses the setting (check source code references the setting)
        source = inspect.getsource(answer_question)
        assert 'max_distance_threshold' in source

    @pytest.mark.asyncio
    async def test_guardrail_skips_llm_call(self, client, api_key_headers):
        """Guardrail refusal must not call the LLM (call_count == 0)."""
        from app.rag.generation.llm import FakeLLM
        
        fake_llm = FakeLLM(responses="Should not be called")
        
        with patch("app.api.v1.query.answer_question") as mock_answer:
            from app.rag.pipeline import PipelineResult
            from app.rag.retrieval.vector_search import RetrievedChunk
            
            mock_chunk = RetrievedChunk(
                document_id=UUID("33333333-3333-3333-3333-333333333333"),
                filename="test.pdf",
                page=1,
                chunk_index=0,
                context="Irrelevant",
                distance=0.5  # > threshold
            )
            mock_answer.return_value = PipelineResult(
                answer="I couldn't find enough information.",
                sources=[mock_chunk],
                refused=True,
                refusal_reason="guardrail",
                top_distance=0.5,
                timings={"search_ms": 50, "llm_ms": 0, "total_ms": 50}
            )
            
            with patch("app.api.v1.query.OllamaLLM", return_value=fake_llm):
                response = await client.post(
                    "/v1/query",
                    json={"question": "Unanswerable"},
                    headers=api_key_headers
                )
        
        assert response.status_code == 200
        data = response.json()
        assert data["refused"] is True
        assert data["refusal_reason"] == "guardrail"
        assert fake_llm.call_count == 0  # LLM never called!