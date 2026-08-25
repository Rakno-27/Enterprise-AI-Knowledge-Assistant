import re
from typing import List, Optional
try:
    import cohere
except ImportError:
    cohere = None

from app.core.config import settings
from app.schemas.chat import DocumentSource


class RerankService:
    """
    Stage 4 Re-ranking Pipeline (Architecture §6 & §7 Stage 4).
    Cross-encoder re-ranking using Cohere Rerank v3 with deterministic fallback
    and retrieval quality gate enforcement (Rules §2).
    """
    def __init__(self):
        self.cohere_client = None
        if cohere and settings.COHERE_API_KEY:
            try:
                self.cohere_client = cohere.ClientV2(api_key=settings.COHERE_API_KEY)
            except Exception as e:
                print(f"[Rerank] Warning: Failed to initialize Cohere client: {e}")

    def _fallback_rerank_score(self, query: str, document_text: str, base_score: float) -> float:
        """
        Cross-encoder heuristic fallback for local/offline execution:
        Evaluates exact token match, bigram proximity, and query coverage.
        """
        query_terms = [t for t in re.findall(r"\b\w+\b", query.lower()) if len(t) > 1]
        if not query_terms:
            return base_score

        doc_lower = document_text.lower()
        # Count term occurrences
        matched_terms = sum(1 for t in query_terms if t in doc_lower)
        coverage_ratio = matched_terms / len(query_terms)

        # Check exact phrase presence
        phrase_bonus = 0.2 if query.lower() in doc_lower else 0.0

        heuristic_score = (0.5 * coverage_ratio) + phrase_bonus + (0.5 * min(1.0, base_score))
        return round(min(1.0, heuristic_score), 4)

    def rerank(
        self,
        query: str,
        documents: List[DocumentSource],
        top_n: int = 5,
        min_threshold: Optional[float] = None
    ) -> List[DocumentSource]:
        """
        Re-ranks top candidates and enforces the retrieval quality gate.
        Pipeline: initial retrieval (top-20) -> Cohere Rerank v3 -> select top-5.
        """
        if not documents:
            return []

        threshold = min_threshold if min_threshold is not None else settings.MIN_RELEVANCE_THRESHOLD

        # 1. Real Cohere Rerank v3 API Call
        if self.cohere_client and settings.COHERE_API_KEY:
            try:
                doc_texts = [d.snippet for d in documents]
                response = self.cohere_client.rerank(
                    model=settings.COHERE_RERANK_MODEL,
                    query=query,
                    documents=doc_texts,
                    top_n=min(top_n, len(documents))
                )

                reranked_results: List[DocumentSource] = []
                for result in response.results:
                    orig_doc = documents[result.index]
                    rerank_score = round(float(result.relevance_score), 4)
                    if rerank_score >= threshold:
                        reranked_results.append(
                            DocumentSource(
                                id=orig_doc.id,
                                title=orig_doc.title,
                                snippet=orig_doc.snippet,
                                score=rerank_score
                            )
                        )
                if reranked_results:
                    return reranked_results
            except Exception as e:
                print(f"[Rerank] Cohere API error: {e}. Falling back to cross-encoder heuristic.")

        # 2. Deterministic Fallback Re-ranking
        scored_candidates = []
        for doc in documents:
            relevance = self._fallback_rerank_score(query, doc.snippet, doc.score)
            if relevance >= threshold:
                scored_candidates.append((doc, relevance))

        # Sort by re-ranked relevance score descending
        scored_candidates.sort(key=lambda x: x[1], reverse=True)

        return [
            DocumentSource(
                id=doc.id,
                title=doc.title,
                snippet=doc.snippet,
                score=score
            )
            for doc, score in scored_candidates[:top_n]
        ]


# Global rerank service instance
rerank_service = RerankService()
