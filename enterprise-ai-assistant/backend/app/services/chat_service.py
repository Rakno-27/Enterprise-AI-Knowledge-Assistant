import re
import uuid
import asyncio
from typing import AsyncGenerator, List, Optional
from datetime import datetime
from sqlalchemy.orm import Session

from openai import OpenAI
try:
    import anthropic
except ImportError:
    anthropic = None

from app.core.config import settings
from app.schemas.chat import ChatCompletionRequest, ChatCompletionResponse, DocumentSource, ChatMessage
from app.services.rag_service import rag_service
from app.models.chat import ChatMessageDB, ConversationDB


# Whole-word greeting detector: matches "hello" or "hi" as standalone words so
# queries such as "which document" or "high priority" are not misidentified.
_GREETING_RE = re.compile(r"\b(?:hello|hi)\b")


class ChatService:
    """
    Enterprise Chat Service supporting multi-provider LLM routing (Architecture §6):
    - Primary: OpenAI GPT-4o / GPT-4o-mini
    - Fallback: Anthropic Claude 3.5 Sonnet
    - Automatic fallback and mock generator for resilient operations.
    """
    def __init__(self):
        self.openai = OpenAI(api_key=settings.OPENAI_API_KEY) if settings.OPENAI_API_KEY else None
        self.anthropic = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY) if (anthropic and settings.ANTHROPIC_API_KEY) else None

    async def generate_response(self, db: Session, request: ChatCompletionRequest) -> ChatCompletionResponse:
        user_message = request.messages[-1].content if request.messages else ""
        sources: List[DocumentSource] = []

        # Retrieve top 3 chunks from Qdrant with hybrid BM25 + Cohere reranking.
        # Limiting to 3 (from 5) keeps context focused and reduces unrelated-chunk noise.
        if request.use_rag and user_message:
            sources = await rag_service.retrieve_context(user_message, top_k=3)

        # Store user message in DB if session_id is provided
        if request.session_id:
            conversation_id = self._get_or_create_conversation(db, request.session_id)
            user_db_msg = ChatMessageDB(
                conversation_id=conversation_id,
                role="user",
                content=user_message,
                timestamp=datetime.utcnow()
            )
            db.add(user_db_msg)
            db.commit()

        # Build grounded context prompt with citation instructions (Architecture §7 Stage 5 & 6).
        # Only inject sources that passed the relevance quality gate to avoid polluting the prompt
        # with weakly-matched chunks (e.g. unrelated CSV rows from other documents).
        context_str = ""
        relevant_sources = [s for s in sources if s.score >= settings.MIN_RELEVANCE_THRESHOLD]
        if relevant_sources:
            context_str = "\n\nRetrieved context from enterprise knowledge base:\n" + "\n".join(
                [f"[Source: {s.title}]: {s.snippet}" for s in relevant_sources]
            )

        system_prompt = (
            "You are an advanced enterprise conversational AI assistant. "
            "You have access to securely indexed internal knowledge bases.\n\n"
            "Grounding and Hallucination Prevention Guidelines (Architecture §7 Stage 6):\n"
            "1. Answer ONLY using facts directly stated in the provided retrieved context.\n"
            "2. For every factual statement, cite the corresponding source in the format: [Source: <document_title>].\n"
            "3. If the retrieved context is empty, insufficient, or unrelated to the question, you MUST refuse to answer or clearly state: "
            "'I cannot find sufficient information in the enterprise knowledge base to answer this question.' rather than fabricate information."
        )

        assistant_content = ""
        used_model = request.model or settings.DEFAULT_MODEL

        # 1. Check if model explicitly requested is Anthropic Claude
        if "claude" in used_model.lower() and self.anthropic:
            try:
                # Sliding window: last 5 turns (10 messages)
                history_turns = request.messages[-11:-1] if len(request.messages) > 1 else []
                history_str = "\n".join([f"{m.role.capitalize()}: {m.content}" for m in history_turns])
                prompt_text = f"{system_prompt}\n\nConversation History (Last 5 turns):\n{history_str}\n\nQuery: {user_message}\n{context_str}"
                response = self.anthropic.messages.create(
                    model=used_model if "claude-" in used_model else settings.FALLBACK_MODEL,
                    max_tokens=2048,
                    messages=[{"role": "user", "content": prompt_text}]
                )
                assistant_content = response.content[0].text
            except Exception as e:
                print(f"[Chat] Anthropic Claude error: {e}. Falling back to mock generator.")
                assistant_content = self._mock_respond(user_message, context_str, used_model)

        # 2. Primary Provider: OpenAI
        elif self.openai and settings.OPENAI_API_KEY:
            try:
                # Prepare conversation history with system prompt
                messages_payload = [{"role": "system", "content": system_prompt}]

                # Append last 5 turns (sliding window, max 10 messages) for context continuity
                sliding_window_messages = request.messages[-11:-1] if len(request.messages) > 1 else []
                for msg in sliding_window_messages:
                    messages_payload.append({"role": msg.role, "content": msg.content})

                # Append current user prompt with injected context
                messages_payload.append({
                    "role": "user",
                    "content": f"Query: {user_message}\n{context_str}"
                })

                chat_response = self.openai.chat.completions.create(
                    model=used_model,
                    messages=messages_payload,
                    temperature=request.temperature or 0.7
                )
                assistant_content = chat_response.choices[0].message.content
            except Exception as e:
                print(f"[Chat] OpenAI API exception: {e}. Attempting Anthropic Claude fallback.")
                # 3. Fallback Provider: Anthropic Claude 3.5 Sonnet
                if self.anthropic:
                    try:
                        history_turns = request.messages[-11:-1] if len(request.messages) > 1 else []
                        history_str = "\n".join([f"{m.role.capitalize()}: {m.content}" for m in history_turns])
                        prompt_text = f"{system_prompt}\n\nConversation History (Last 5 turns):\n{history_str}\n\nQuery: {user_message}\n{context_str}"
                        response = self.anthropic.messages.create(
                            model=settings.FALLBACK_MODEL,
                            max_tokens=2048,
                            messages=[{"role": "user", "content": prompt_text}]
                        )
                        assistant_content = response.content[0].text
                    except Exception as ant_err:
                        print(f"[Chat] Anthropic fallback error: {ant_err}. Falling back to mock response.")
                        assistant_content = self._mock_respond(user_message, context_str, used_model)
                else:
                    assistant_content = self._mock_respond(user_message, context_str, used_model)
        else:
            assistant_content = self._mock_respond(user_message, context_str, used_model)

        # Save assistant message to DB
        if request.session_id:
            conversation_id = self._get_or_create_conversation(db, request.session_id)
            assistant_db_msg = ChatMessageDB(
                conversation_id=conversation_id,
                role="assistant",
                content=assistant_content,
                timestamp=datetime.utcnow()
            )
            db.add(assistant_db_msg)
            db.commit()

        return ChatCompletionResponse(
            id=f"chatcmpl-{uuid.uuid4().hex[:12]}",
            role="assistant",
            content=assistant_content,
            model=used_model,
            created=datetime.utcnow(),
            sources=sources
        )

    async def generate_stream(self, db: Session, request: ChatCompletionRequest) -> AsyncGenerator[str, None]:
        response = await self.generate_response(db, request)
        words = response.content.split(" ")
        for i, word in enumerate(words):
            await asyncio.sleep(0.02)  # Simulate typing streaming chunk delay
            chunk = word + (" " if i < len(words) - 1 else "")
            yield chunk

    def _mock_respond(self, query: str, context: str, model: str) -> str:
        """Synthesize a grounded answer from retrieved context without calling an LLM.

        This fallback is used when no real LLM API keys are configured.  It extracts
        each source's text, formats a concise sentence-level answer, and appends
        proper source attribution -- instead of dumping the raw context string.
        """
        if _GREETING_RE.search(query.lower()):
            return "Hello! I am your Enterprise AI Assistant. How can I assist you with your workflows, document retrieval, or analytics today?"

        if not context:
            return (
                "I cannot find sufficient information in the enterprise knowledge base to answer this question. "
                "Please upload relevant documentation using the Knowledge Base manager."
            )

        # Parse individual [Source: title]: snippet lines from the injected context block.
        # context_str format: "\n\nRetrieved context from enterprise knowledge base:\n[Source: X]: text\n[Source: Y]: text"
        source_pattern = re.compile(r"\[Source:\s*(.+?)\]:\s*(.+?)(?=\n\[Source:|$)", re.DOTALL)
        matches = source_pattern.findall(context)

        if not matches:
            # Context block present but unparseable — return a safe no-answer message
            return (
                "I cannot find sufficient information in the enterprise knowledge base to answer this question."
            )

        # Build a short synthesized answer: use the first (most relevant) source's text
        # and append attribution for every source cited.
        primary_title, primary_text = matches[0]
        primary_text = primary_text.strip()
        answer_lines = [primary_text]

        # Add attributions
        seen_titles: set = set()
        attribution_parts = []
        for title, _ in matches:
            title = title.strip()
            if title not in seen_titles:
                attribution_parts.append(f"[Source: {title}]")
                seen_titles.add(title)

        if attribution_parts:
            answer_lines.append("\n" + " | ".join(attribution_parts))

        return "\n".join(answer_lines)

    def _get_or_create_conversation(self, db: Session, session_id: str) -> str:
        """Return the conversation_id for the given session_id."""
        existing = db.query(ConversationDB).filter(ConversationDB.id == session_id).first()
        if existing:
            return existing.id
        conversation = ConversationDB(id=session_id)
        db.add(conversation)
        db.commit()
        db.refresh(conversation)
        return conversation.id

    async def get_session_history(self, db: Session, session_id: str) -> List[ChatMessage]:
        messages = (
            db.query(ChatMessageDB)
            .filter(ChatMessageDB.conversation_id == session_id)
            .order_by(ChatMessageDB.timestamp.asc())
            .all()
        )
        return [
            ChatMessage(
                role=msg.role,
                content=msg.content,
                timestamp=msg.timestamp
            )
            for msg in messages
        ]


chat_service = ChatService()
