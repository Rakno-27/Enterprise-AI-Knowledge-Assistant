import os
import sys
from unittest.mock import MagicMock, patch
import pytest
from sqlalchemy.orm import Session

# Add backend to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from app.core.config import settings
from app.services.chunking_service import (
    ChunkingStrategy,
    ParentChildChunker,
    SemanticChunker,
    StructuralChunker,
    RecursiveCharacterChunker,
    FixedTokenChunker,
    chunking_engine,
)
from app.services.rag_service import rag_service
from app.services.chat_service import ChatService
from app.schemas.chat import ChatCompletionRequest, ChatMessage, DocumentSource


# ---------------------------------------------------------------------------
# 1. Stage 1: Document Chunking Strategy Tests (Architecture §7 Stage 1)
# ---------------------------------------------------------------------------

def test_parent_child_chunker():
    """Verify Parent-Child chunking generates small child chunks with full parent context."""
    chunker = ParentChildChunker(parent_size=500, child_size=100, child_overlap=20)
    text = (
        "Enterprise AI Assistant provides high performance multi-tenant search. "
        "PostgreSQL 16 enforces row level security policies. "
        "Qdrant vector database indexes embeddings for hybrid retrieval. "
        "Cohere Rerank v3 cross-encoder reorders the candidate pool for precision. "
        "Anthropic Claude 3.5 Sonnet serves as redundant fallback."
    )
    chunks = chunker.chunk(text, page_number=1)
    assert len(chunks) > 1
    for c in chunks:
        assert c["strategy"] == ChunkingStrategy.PARENT_CHILD.value
        assert "parent_text" in c
        assert len(c["text"]) <= 100
        assert c["parent_text"] in text


def test_semantic_chunker_sentence_integrity():
    """Verify Semantic chunker respects sentence boundaries."""
    chunker = SemanticChunker(target_chunk_size=80, max_chunk_size=150)
    text = "First sentence is clear. Second sentence explains security. Third sentence is about caching."
    chunks = chunker.chunk(text)
    assert len(chunks) >= 1
    for c in chunks:
        assert c["strategy"] == ChunkingStrategy.SEMANTIC.value
        assert c["text"].endswith(".")


def test_structural_chunker_markdown_sections():
    """Verify Structural chunker extracts markdown sections by headers."""
    chunker = StructuralChunker()
    md_text = (
        "# Overview\nThis is the system overview.\n\n"
        "## Authentication\nAuth0 and RS256 JWT tokens are used.\n\n"
        "## Vector Search\nQdrant collection stores 1536 dim embeddings."
    )
    chunks = chunker.chunk(md_text)
    assert len(chunks) == 3
    headings = [c["section_heading"] for c in chunks]
    assert "# Overview" in headings
    assert "## Authentication" in headings
    assert "## Vector Search" in headings


def test_chunking_engine_adaptive_dispatch():
    """Verify ChunkingEngine dispatches to the correct strategy per file type."""
    pages_pdf = [{"text": "Long quarterly financial report contents.", "page_number": 1}]
    pdf_chunks = chunking_engine.chunk_document(pages_pdf, file_type="pdf")
    assert pdf_chunks[0]["strategy"] == ChunkingStrategy.PARENT_CHILD.value

    pages_md = [{"text": "# Architecture\nFastAPI backend with Qdrant.", "page_number": None}]
    md_chunks = chunking_engine.chunk_document(pages_md, file_type="md")
    assert md_chunks[0]["strategy"] == ChunkingStrategy.STRUCTURAL.value

    pages_doc = [{"text": "Internal employee handbook guidelines. Read carefully.", "page_number": None}]
    doc_chunks = chunking_engine.chunk_document(pages_doc, file_type="docx")
    assert doc_chunks[0]["strategy"] == ChunkingStrategy.SEMANTIC.value


# ---------------------------------------------------------------------------
# 2. Stage 2: Embedding Generation Caching Tests (Architecture §7 Stage 2)
# ---------------------------------------------------------------------------

def test_embedding_generation_caching():
    """Verify embedding cache stores and retrieves identical texts without recomputing."""
    sample_text = "Caching reduces redundant embedding API calls."
    rag_service._embedding_cache.clear()

    vec1 = rag_service._get_embedding(sample_text)
    assert sample_text in rag_service._embedding_cache

    # Second fetch must hit cache
    vec2 = rag_service._get_embedding(sample_text)
    assert vec1 == vec2


# ---------------------------------------------------------------------------
# 3. Section 7.1: Multi-Query Retrieval Tests (Architecture §7.1)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_multi_query_retrieval():
    """Verify multi_query_retrieval queries variations and fuses results."""
    mock_point = MagicMock()
    mock_point.score = 0.90
    mock_point.payload = {
        "doc_id": "doc-policy-2026",
        "title": "Data Governance Policy",
        "text": "All enterprise data must be encrypted with AES-256 and backed up daily.",
        "client_id": "client-1"
    }
    mock_search = MagicMock()
    mock_search.points = [mock_point]

    with patch.object(rag_service.qdrant, "query_points", return_value=mock_search):
        results = await rag_service.multi_query_retrieval(
            query="Data encryption policy",
            top_k=2,
            client_id="client-1"
        )
        assert len(results) > 0
        assert results[0].id == "doc-policy-2026"
        assert "AES-256" in results[0].snippet


# ---------------------------------------------------------------------------
# 4. Stage 5 & 6: Grounded Prompt & 5-Turn Sliding Window Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_chat_service_grounded_citation_prompt_assembly():
    """Verify chat service formats [Source: doc_title] citations and adheres to 5-turn sliding window."""
    mock_db = MagicMock(spec=Session)
    mock_openai = MagicMock()
    mock_choice = MagicMock()
    mock_choice.message.content = "According to [Source: Policy.pdf], encryption is AES-256."
    mock_chat_resp = MagicMock()
    mock_chat_resp.choices = [mock_choice]
    mock_openai.chat.completions.create.return_value = mock_chat_resp

    service = ChatService()
    service.openai = mock_openai

    # Create 12 historical messages (6 turns)
    messages = [ChatMessage(role="user" if i % 2 == 0 else "assistant", content=f"Message {i}") for i in range(12)]
    messages.append(ChatMessage(role="user", content="What is the encryption standard?"))

    req = ChatCompletionRequest(
        messages=messages,
        model="gpt-4o-mini",
        use_rag=False
    )

    with patch.object(settings, "OPENAI_API_KEY", "mock_key"):
        res = await service.generate_response(mock_db, req)
        assert res.content == "According to [Source: Policy.pdf], encryption is AES-256."
        # Verify call was made
        call_kwargs = mock_openai.chat.completions.create.call_args[1]
        sent_messages = call_kwargs["messages"]
        # System prompt + at most 10 history messages + 1 user prompt
        assert len(sent_messages) <= 12
        assert "Grounding and Hallucination Prevention" in sent_messages[0]["content"]
