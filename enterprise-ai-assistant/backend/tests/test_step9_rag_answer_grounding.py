"""
test_step9_rag_answer_grounding.py

Regression tests for the RAG answer-generation fix (Checkpoint 11).

Covers:
1. Factual question -> concise grounded answer (not raw context dump)
2. Source attribution in the synthesized answer
3. Irrelevant retrieved chunks are NOT blindly copied into the answer
4. No supporting knowledge -> appropriate "cannot find" fallback message
5. Real LLM path: verify context_str is built only from relevant sources
"""
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from sqlalchemy.orm import Session

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.config import settings
from app.schemas.chat import (
    ChatCompletionRequest,
    ChatMessage,
    DocumentSource,
)
from app.services.chat_service import ChatService


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_request(user_text: str, use_rag: bool = True) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        messages=[ChatMessage(role="user", content=user_text)],
        model="gpt-4o-mini",
        use_rag=use_rag,
    )


def _incident_source() -> DocumentSource:
    return DocumentSource(
        id="doc-ir-001",
        title="sample_incident_response.pdf",
        snippet="Incident response protocol requires notifying security within 15 minutes of breach.",
        score=0.92,
    )


def _bug_report_source() -> DocumentSource:
    """Weakly relevant CSV chunk - should be filtered when score is below threshold."""
    return DocumentSource(
        id="doc-bug-023",
        title="bug_reports.csv",
        snippet="BUG-1023: login button misaligned on Firefox 115; severity=low.",
        score=0.18,  # Well below MIN_RELEVANCE_THRESHOLD (0.35)
    )


# ---------------------------------------------------------------------------
# 1. Factual question yields a concise synthesized answer, not a raw dump
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_factual_question_yields_concise_answer():
    """
    When an LLM API is not available and the mock path is taken,
    the answer must be a readable sentence from the primary source --
    NOT the raw '[Source: ...]: ...' context string verbatim.
    """
    mock_db = MagicMock(spec=Session)

    service = ChatService()
    service.openai = None   # Force mock path
    service.anthropic = None

    source = _incident_source()

    with patch("app.services.chat_service.rag_service.retrieve_context",
               new=AsyncMock(return_value=[source])), \
         patch.object(settings, "MIN_RELEVANCE_THRESHOLD", 0.35):

        req = _make_request("What is the incident response notification timeframe?")
        resp = await service.generate_response(mock_db, req)

    answer = resp.content

    # The answer must contain the factual statement from the source
    assert "15 minutes" in answer or "notif" in answer.lower(), (
        f"Expected key fact in answer, got: {answer!r}"
    )

    # The raw '[Source: ...]' label syntax must NOT be present at the very start
    # of the answer -- that would indicate context was dumped unchanged.
    assert not answer.strip().startswith("[Source:"), (
        f"Answer starts with raw context dump marker: {answer[:80]!r}"
    )

    # The answer must NOT contain the context preamble header
    assert "Retrieved context from enterprise knowledge base:" not in answer, (
        "Raw context preamble leaked into the answer"
    )


# ---------------------------------------------------------------------------
# 2. Source attribution appears in the synthesized answer
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_source_attribution_in_answer():
    """
    The mock synthesizer must append '[Source: <title>]' (bracketed, matching the
    documented grounding contract) to the synthesized answer.
    """
    mock_db = MagicMock(spec=Session)
    service = ChatService()
    service.openai = None
    service.anthropic = None

    source = _incident_source()

    with patch("app.services.chat_service.rag_service.retrieve_context",
               new=AsyncMock(return_value=[source])), \
         patch.object(settings, "MIN_RELEVANCE_THRESHOLD", 0.35):

        req = _make_request("What is the incident response notification timeframe?")
        resp = await service.generate_response(mock_db, req)

    answer = resp.content
    # The bracketed [Source: title] format must be present
    assert "[Source: sample_incident_response.pdf]" in answer, (
        f"Bracketed [Source: title] citation must appear in the answer. Got: {answer!r}"
    )
    # Also verify the sources list in the response contains the document
    assert any(s.title == "sample_incident_response.pdf" for s in (resp.sources or [])), (
        "sources list must contain the retrieved document"
    )


# ---------------------------------------------------------------------------
# 3. Irrelevant retrieved chunks are not blindly dumped into the answer
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_irrelevant_chunks_not_blindly_dumped():
    """
    Chunks with a score below MIN_RELEVANCE_THRESHOLD must not appear in the
    context injected into the LLM prompt, and must not appear verbatim in the
    mock answer when the primary chunk is also irrelevant.
    """
    mock_db = MagicMock(spec=Session)
    service = ChatService()
    service.openai = None
    service.anthropic = None

    # Only supply a low-relevance bug_reports chunk
    low_relevance_source = _bug_report_source()  # score=0.18, threshold=0.35

    with patch("app.services.chat_service.rag_service.retrieve_context",
               new=AsyncMock(return_value=[low_relevance_source])), \
         patch.object(settings, "MIN_RELEVANCE_THRESHOLD", 0.35):

        req = _make_request("What is the incident response notification timeframe?")
        resp = await service.generate_response(mock_db, req)

    answer = resp.content

    # The low-relevance snippet text must not be verbatim in the answer
    assert "BUG-1023" not in answer, (
        f"Low-relevance bug report chunk leaked into answer: {answer!r}"
    )

    # Since all retrieved sources were below threshold, context_str is empty ->
    # the answer must be a "cannot find" message
    cannot_answer_signals = ["cannot find", "not found", "insufficient", "knowledge base", "upload"]
    assert any(sig in answer.lower() for sig in cannot_answer_signals), (
        f"Expected no-knowledge fallback when all chunks are below threshold. Got: {answer!r}"
    )


# ---------------------------------------------------------------------------
# 4. No supporting knowledge -> appropriate "not found" response
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_no_knowledge_fallback():
    """
    When retrieve_context returns an empty list (no documents indexed),
    the answer must clearly state that information could not be found.
    """
    mock_db = MagicMock(spec=Session)
    service = ChatService()
    service.openai = None
    service.anthropic = None

    with patch("app.services.chat_service.rag_service.retrieve_context",
               new=AsyncMock(return_value=[])):

        req = _make_request("What is the quarterly budget for Q3 2025?")
        resp = await service.generate_response(mock_db, req)

    answer = resp.content

    # Must indicate it cannot answer
    cannot_answer_signals = ["cannot find", "not found", "insufficient", "knowledge base", "upload"]
    assert any(sig in answer.lower() for sig in cannot_answer_signals), (
        f"No 'cannot answer' signal found. Got: {answer!r}"
    )


# ---------------------------------------------------------------------------
# 5. Real LLM path: context_str only contains sources above threshold
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_llm_path_context_only_has_relevant_sources():
    """
    When a real LLM (OpenAI mock) is available, verify that the context
    injected into the messages payload only contains sources with
    score >= MIN_RELEVANCE_THRESHOLD.
    """
    mock_db = MagicMock(spec=Session)
    mock_openai = MagicMock()
    mock_choice = MagicMock()
    mock_choice.message.content = (
        "Security must be notified within 15 minutes. [Source: sample_incident_response.pdf]"
    )
    mock_chat_resp = MagicMock()
    mock_chat_resp.choices = [mock_choice]
    mock_openai.chat.completions.create.return_value = mock_chat_resp

    service = ChatService()
    service.openai = mock_openai

    high_score = _incident_source()      # score=0.92 - passes threshold
    low_score = _bug_report_source()     # score=0.18 - below threshold

    with patch("app.services.chat_service.rag_service.retrieve_context",
               new=AsyncMock(return_value=[high_score, low_score])), \
         patch.object(settings, "OPENAI_API_KEY", "mock-key"), \
         patch.object(settings, "MIN_RELEVANCE_THRESHOLD", 0.35):

        req = _make_request("What is the incident response notification timeframe?")
        resp = await service.generate_response(mock_db, req)

    # Inspect the actual call made to openai
    call_kwargs = mock_openai.chat.completions.create.call_args[1]
    sent_messages = call_kwargs["messages"]
    # Find the user-turn message that contains the injected context
    user_turns = [m for m in sent_messages if m["role"] == "user"]
    assert user_turns, "No user message sent to OpenAI"
    context_payload = user_turns[-1]["content"]

    # High-relevance source MUST be injected
    assert "sample_incident_response.pdf" in context_payload, (
        "High-relevance source must appear in LLM context payload"
    )
    # Low-relevance source MUST NOT be injected
    assert "bug_reports.csv" not in context_payload, (
        "Low-relevance source must be excluded from LLM context payload"
    )
