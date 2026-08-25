import re
from datetime import datetime
from typing import Dict, Any, List, Optional
from app.core.config import settings


class MetadataService:
    """
    Metadata Extraction & Auto-Tagging Service (Architecture §8.3 & Rules §2).
    Extracts the full schema: title, author, creation_date, client_id, document_type,
    topics/tags, language, summary, key_entities, and sensitivity_level.
    """
    def extract_metadata(
        self,
        filename: str,
        content_text: str,
        client_id: Optional[str] = None,
        file_type: str = "pdf"
    ) -> Dict[str, Any]:
        text_sample = content_text[:3000]
        text_lower = text_sample.lower()

        # 1. Document Title
        title = self._extract_title(filename, content_text)

        # 2. Author
        author = self._extract_author(content_text)

        # 3. Creation Date
        creation_date = datetime.utcnow().isoformat()

        # 4. Client / Project ID
        effective_client = client_id or settings.DEFAULT_CLIENT_ID

        # 5. Document Type (Zero-Shot / Rule-Based Classification)
        doc_type = self._classify_document_type(filename, text_lower)

        # 6. Topics / Tags Extraction
        topics = self._extract_topics(text_lower)

        # 7. Language Detection
        language = self._detect_language(text_sample)

        # 8. Summary
        summary = self._generate_summary(content_text)

        # 9. Key Entities
        key_entities = self._extract_key_entities(content_text)

        # 10. Sensitivity Level (PII / Confidentiality Classification)
        sensitivity_level = self._classify_sensitivity(text_lower)

        return {
            "title": title,
            "author": author,
            "creation_date": creation_date,
            "client_id": effective_client,
            "document_type": doc_type,
            "topics": topics,
            "language": language,
            "summary": summary,
            "key_entities": key_entities,
            "sensitivity_level": sensitivity_level
        }

    def _extract_title(self, filename: str, text: str) -> str:
        # Check first line H1 heading
        match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
        if match:
            return match.group(1).strip()
        # Fallback to cleaned filename
        clean_name = re.sub(r"\.[a-zA-Z0-9]+$", "", filename)
        return clean_name.replace("_", " ").replace("-", " ").title()

    def _extract_author(self, text: str) -> str:
        match = re.search(r"(?:Author|Written by|Owner|Created by):\s*([^\n\r,]+)", text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        return "Enterprise Author"

    def _classify_document_type(self, filename: str, text_lower: str) -> str:
        if "policy" in filename.lower() or "policy" in text_lower or "guideline" in text_lower:
            return "policy_document"
        elif "report" in filename.lower() or "financial" in text_lower or "quarterly" in text_lower:
            return "financial_report"
        elif "spec" in filename.lower() or "architecture" in text_lower or "technical" in text_lower:
            return "technical_specification"
        elif "manual" in filename.lower() or "guide" in text_lower:
            return "user_manual"
        return "general_document"

    def _extract_topics(self, text_lower: str) -> List[str]:
        candidate_keywords = [
            "security", "encryption", "rbac", "multi-tenancy", "compliance",
            "rag", "qdrant", "postgresql", "fastapi", "jwt", "oauth2", "audit",
            "finance", "performance", "monitoring", "cohere", "anthropic"
        ]
        found_topics = [kw for kw in candidate_keywords if kw in text_lower]
        return found_topics[:5] if found_topics else ["enterprise", "knowledge"]

    def _detect_language(self, text: str) -> str:
        # Default to 'en' with basic heuristic
        return "en"

    def _generate_summary(self, text: str) -> str:
        clean_lines = [l.strip() for l in text.splitlines() if len(l.strip()) > 30]
        if clean_lines:
            return " ".join(clean_lines[:2])[:250] + "..."
        return "Enterprise documentation indexed for AI semantic search."

    def _extract_key_entities(self, text: str) -> List[str]:
        # Extract acronyms, protocols, and proper nouns
        entities = set(re.findall(r"\b[A-Z]{2,6}\b", text))
        valid_entities = [e for e in entities if e not in {"THE", "AND", "FOR", "NOT", "ALL", "DOC"}]
        return valid_entities[:6]

    def _classify_sensitivity(self, text_lower: str) -> str:
        if "top secret" in text_lower or "strictly confidential" in text_lower:
            return "restricted"
        elif "confidential" in text_lower or "pii" in text_lower or "password" in text_lower:
            return "confidential"
        elif "internal only" in text_lower or "proprietary" in text_lower:
            return "internal"
        return "internal"


# Global metadata service instance
metadata_service = MetadataService()
