import os
import sys
from unittest.mock import MagicMock, patch
import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy.orm import Session

# Add backend to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from app.main import app
from app.core.config import settings
from app.schemas.chat import DocumentSource, ChatCompletionRequest, ChatMessage
from app.services.rerank_service import RerankService, rerank_service
from app.services.storage_service import StorageService, storage_service
from app.services.chat_service import ChatService, chat_service
from app.services.rag_service import rag_service


# ---------------------------------------------------------------------------
# 1. Cohere Re-Ranking & Retrieval Quality Gate Tests (Architecture §7 Stage 4)
# ---------------------------------------------------------------------------

def test_rerank_service_reorders_and_filters_by_threshold():
    """Verify that rerank service re-orders docs and filters out candidates below threshold."""
    docs = [
        DocumentSource(id="doc-irrelevant", title="Lunch Menu", snippet="Today's cafeteria menu includes pizza and salad.", score=0.8),
        DocumentSource(id="doc-relevant", title="Security Protocol", snippet="Enterprise encryption standards require TLS 1.3 for all in-transit communications.", score=0.6),
        DocumentSource(id="doc-partial", title="Network Notes", snippet="Port 443 handles secure TLS traffic.", score=0.5),
    ]

    # Query for encryption standard
    reranked = rerank_service.rerank(
        query="TLS 1.3 encryption protocol standard",
        documents=docs,
        top_n=2,
        min_threshold=0.3
    )

    assert len(reranked) > 0
    # The most relevant document about TLS 1.3 must be ranked #1
    assert reranked[0].id == "doc-relevant"
    assert "TLS 1.3" in reranked[0].snippet


def test_retrieval_quality_gate_filters_low_scores():
    """Verify retrieval quality gate excludes chunks below MIN_RELEVANCE_THRESHOLD."""
    docs = [
        DocumentSource(id="doc-noise", title="Noise Doc", snippet="Completely unrelated contents about baking bread.", score=0.1),
    ]

    # With high threshold, noise doc should be filtered out
    reranked = rerank_service.rerank(
        query="PostgreSQL database indexing optimization",
        documents=docs,
        top_n=5,
        min_threshold=0.5
    )

    assert len(reranked) == 0


# ---------------------------------------------------------------------------
# 2. S3/MinIO Object Storage with Client Prefix Tests (Rules §3)
# ---------------------------------------------------------------------------

def test_storage_service_client_prefix_isolation():
    """Verify object storage enforces {client_id}/{doc_id}/{filename} prefix isolation."""
    storage = StorageService()
    client_id = "client_globex"
    doc_id = "doc_456"
    filename = "Financial_Report_2026.pdf"
    content = b"%PDF-1.4 Mock Binary Content"

    # Upload
    s3_uri = storage.upload_file(client_id, doc_id, filename, content)
    assert s3_uri.startswith(f"s3://{storage.bucket_name}/client_globex/doc_456/Financial_Report_2026.pdf")

    # Download
    downloaded = storage.download_file(s3_uri)
    assert downloaded == content

    # Presigned URL
    url = storage.generate_presigned_url(s3_uri, expires_in=1800)
    assert "client_globex/doc_456/Financial_Report_2026.pdf" in url
    assert "expires_in=1800" in url

    # Delete
    assert storage.delete_file(s3_uri) is True
    assert storage.download_file(s3_uri) is None


# ---------------------------------------------------------------------------
# 3. Anthropic Claude 3.5 Sonnet Routing & Fallback Tests (Architecture §6)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_chat_service_anthropic_fallback_on_openai_error():
    """Verify chat service falls back to Anthropic when OpenAI raises an exception."""
    mock_db = MagicMock(spec=Session)
    mock_anthropic = MagicMock()
    mock_response = MagicMock()
    mock_block = MagicMock()
    mock_block.text = "Anthropic Claude 3.5 Sonnet fallback response."
    mock_response.content = [mock_block]
    mock_anthropic.messages.create.return_value = mock_response

    service = ChatService()
    service.anthropic = mock_anthropic
    mock_openai = MagicMock()
    mock_openai.chat.completions.create.side_effect = Exception("OpenAI Rate Limit")
    service.openai = mock_openai

    with patch.object(settings, "OPENAI_API_KEY", "mock_key"):
        req = ChatCompletionRequest(
            messages=[ChatMessage(role="user", content="Explain multi-tenant architecture")],
            model="gpt-4o-mini",
            use_rag=False
        )
        res = await service.generate_response(mock_db, req)
        assert res.content == "Anthropic Claude 3.5 Sonnet fallback response."
        assert mock_anthropic.messages.create.called


# ---------------------------------------------------------------------------
# 4. Prometheus /metrics Endpoint Test (Architecture §6)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_prometheus_metrics_endpoint():
    """Verify GET /api/v1/metrics returns Prometheus plain-text metrics format."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.get("/api/v1/metrics")
        assert response.status_code == 200
        assert "text/plain" in response.headers["content-type"]
        text_content = response.text
        assert "http_requests_total" in text_content
        assert "rag_retrieval_latency_seconds" in text_content
        assert "rerank_score_distribution" in text_content


# ---------------------------------------------------------------------------
# 5. Hybrid Search + Re-ranking End-to-End Pipeline Test
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rag_retrieve_context_with_rerank_pipeline():
    """Verify retrieve_context executes full hybrid retrieval + cross-encoder re-ranking."""
    mock_point_1 = MagicMock()
    mock_point_1.score = 0.88
    mock_point_1.payload = {
        "doc_id": "doc-policy",
        "title": "Access Policy",
        "text": "All employees must use MFA authentication when accessing internal systems.",
        "client_id": "client-1"
    }

    mock_search_result = MagicMock()
    mock_search_result.points = [mock_point_1]

    with patch.object(rag_service.qdrant, "query_points", return_value=mock_search_result):
        results = await rag_service.retrieve_context(
            query="MFA authentication requirements",
            top_k=1,
            client_id="client-1"
        )
        assert len(results) == 1
        assert results[0].id == "doc-policy"
        assert "MFA authentication" in results[0].snippet
