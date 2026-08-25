import os
import sys
from unittest.mock import MagicMock, patch
import pytest

# Add backend to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from app.core.config import settings
from app.schemas.chat import DocumentSource
from app.services.rag_service import rag_service


def test_tokenize_alphanumeric_and_acronyms():
    """Verify that _tokenize extracts clean lowercase tokens including acronyms and codes."""
    tokens = rag_service._tokenize("API-Gateway error 500 in OAuth2 service!")
    assert "api" in tokens
    assert "gateway" in tokens
    assert "error" in tokens
    assert "500" in tokens
    assert "oauth2" in tokens
    assert "service" in tokens


def test_bm25_search_scoring_and_ranking():
    """Verify that BM25 ranks chunks with exact keyword matches higher."""
    chunks = [
        {"doc_id": "doc-1", "title": "General Policy", "text": "This document contains general enterprise policies and guidelines."},
        {"doc_id": "doc-2", "title": "Error Code Guide", "text": "Error ERR-404 occurs when a resource endpoint cannot be located on the server."},
        {"doc_id": "doc-3", "title": "Database Overview", "text": "PostgreSQL database indexing and performance tuning documentation."},
    ]

    # Query for specific error code
    results = rag_service._bm25_search(query="ERR-404 endpoint resource", candidate_chunks=chunks, top_k=3)
    assert len(results) > 0
    assert results[0].id == "doc-2"
    assert "ERR-404" in results[0].snippet


def test_reciprocal_rank_fusion_math_and_weights():
    """Verify that Reciprocal Rank Fusion correctly fuses dense and sparse rankings."""
    dense = [
        DocumentSource(id="doc-A", title="Doc A", snippet="Semantic match for query topic", score=0.95),
        DocumentSource(id="doc-B", title="Doc B", snippet="General overview text", score=0.80),
        DocumentSource(id="doc-C", title="Doc C", snippet="Another topic", score=0.70),
    ]

    sparse = [
        DocumentSource(id="doc-B", title="Doc B", snippet="General overview text", score=3.5),
        DocumentSource(id="doc-D", title="Doc D", snippet="Exact keyword match for query", score=2.8),
        DocumentSource(id="doc-A", title="Doc A", snippet="Semantic match for query topic", score=1.2),
    ]

    # Run RRF with k=60, alpha_dense=0.7, alpha_sparse=0.3
    fused = rag_service._reciprocal_rank_fusion(
        dense_results=dense,
        sparse_results=sparse,
        top_k=4,
        k=60,
        alpha_dense=0.7,
        alpha_sparse=0.3
    )

    assert len(fused) == 4
    fused_ids = [d.id for d in fused]
    # Both Doc A (dense #1, sparse #3) and Doc B (dense #2, sparse #1) should be at the top
    assert fused_ids[0] in ["doc-A", "doc-B"]
    assert fused_ids[1] in ["doc-A", "doc-B"]
    # All scores should be positive float values
    for d in fused:
        assert d.score > 0


@pytest.mark.asyncio
async def test_hybrid_retrieve_context_end_to_end():
    """Verify retrieve_context performs dense retrieval, BM25 ranking, and RRF fusion."""
    mock_point_1 = MagicMock()
    mock_point_1.score = 0.92
    mock_point_1.payload = {
        "doc_id": "doc-net",
        "title": "Network Config",
        "text": "TLS 1.3 protocol configuration for enterprise services.",
        "client_id": "client-1"
    }

    mock_point_2 = MagicMock()
    mock_point_2.score = 0.75
    mock_point_2.payload = {
        "doc_id": "doc-auth",
        "title": "Auth Policy",
        "text": "OAuth2 Bearer token authentication and JWT validation standards.",
        "client_id": "client-1"
    }

    mock_search_result = MagicMock()
    mock_search_result.points = [mock_point_1, mock_point_2]

    with patch.object(rag_service.qdrant, "query_points", return_value=mock_search_result):
        results = await rag_service.retrieve_context(
            query="JWT validation token",
            top_k=2,
            client_id="client-1"
        )
        assert len(results) == 2
        # Doc Auth should receive boost from BM25 matching "JWT validation"
        assert any(r.id == "doc-auth" for r in results)
        assert any(r.id == "doc-net" for r in results)


@pytest.mark.asyncio
async def test_hybrid_retrieve_context_fallback_on_error():
    """Verify retrieve_context falls back gracefully when vector store is offline."""
    with patch.object(rag_service.qdrant, "query_points", side_effect=Exception("Qdrant offline")):
        results = await rag_service.retrieve_context(
            query="enterprise policy",
            top_k=2,
            client_id=None
        )
        assert len(results) > 0
        assert results[0].id == "doc-enterprise-policy-001"
