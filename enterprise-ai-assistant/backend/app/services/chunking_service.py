import re
from typing import List, Dict, Any, Optional
from enum import Enum


class ChunkingStrategy(str, Enum):
    FIXED_TOKEN = "fixed_token"
    RECURSIVE_CHARACTER = "recursive_character"
    SEMANTIC = "semantic"
    PARENT_CHILD = "parent_child"
    STRUCTURAL = "structural"


class FixedTokenChunker:
    """Fixed Token Chunking (512 tokens / ~2000 chars, 50 tokens / ~200 chars overlap)."""
    def __init__(self, chunk_size_tokens: int = 512, overlap_tokens: int = 50):
        self.chunk_size = chunk_size_tokens * 4  # approx 4 chars per token
        self.overlap = overlap_tokens * 4

    def chunk(self, text: str, page_number: Optional[int] = None) -> List[Dict[str, Any]]:
        if not text:
            return []
        chunks = []
        start = 0
        while start < len(text):
            end = start + self.chunk_size
            chunk_text = text[start:end].strip()
            if chunk_text:
                chunks.append({
                    "text": chunk_text,
                    "page_number": page_number,
                    "strategy": ChunkingStrategy.FIXED_TOKEN.value
                })
            start = end - self.overlap
            if start <= start + self.overlap - self.chunk_size:
                start = end
        return chunks


class RecursiveCharacterChunker:
    """Recursive Character Chunking (500–1000 chars, 100 chars overlap)."""
    def __init__(self, chunk_size: int = 1000, chunk_overlap: int = 100):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def chunk(self, text: str, page_number: Optional[int] = None) -> List[Dict[str, Any]]:
        if not text:
            return []
        if len(text) <= self.chunk_size:
            return [{
                "text": text.strip(),
                "page_number": page_number,
                "strategy": ChunkingStrategy.RECURSIVE_CHARACTER.value
            }]

        chunks = []
        start = 0
        while start < len(text):
            end = start + self.chunk_size
            chunk_text = text[start:end]

            if end < len(text):
                lookback = max(start, end - 150)
                boundary_idx = -1
                for char in ['\n\n', '\n', '. ', ' ']:
                    pos = text.rfind(char, lookback, end)
                    if pos != -1:
                        boundary_idx = pos + len(char)
                        break
                if boundary_idx != -1:
                    end = boundary_idx
                    chunk_text = text[start:end]

            chunk_text = chunk_text.strip()
            if chunk_text:
                chunks.append({
                    "text": chunk_text,
                    "page_number": page_number,
                    "strategy": ChunkingStrategy.RECURSIVE_CHARACTER.value
                })
            start = end - self.chunk_overlap
            if start <= start + self.chunk_overlap - self.chunk_size:
                start = end
        return chunks


class SemanticChunker:
    """Semantic Chunking: sentence-aware and paragraph-aware boundary alignment."""
    def __init__(self, target_chunk_size: int = 800, max_chunk_size: int = 1200):
        self.target_size = target_chunk_size
        self.max_size = max_chunk_size

    def chunk(self, text: str, page_number: Optional[int] = None) -> List[Dict[str, Any]]:
        if not text:
            return []
        # Split text into logical sentences
        sentences = re.split(r"(?<=[.?!])\s+", text)
        chunks = []
        current_chunk: List[str] = []
        current_len = 0

        for sentence in sentences:
            sentence = sentence.strip()
            if not sentence:
                continue

            sentence_len = len(sentence)
            if current_len + sentence_len > self.target_size and current_chunk:
                chunk_str = " ".join(current_chunk).strip()
                chunks.append({
                    "text": chunk_str,
                    "page_number": page_number,
                    "strategy": ChunkingStrategy.SEMANTIC.value
                })
                current_chunk = [sentence]
                current_len = sentence_len
            else:
                current_chunk.append(sentence)
                current_len += sentence_len + 1

        if current_chunk:
            chunk_str = " ".join(current_chunk).strip()
            chunks.append({
                "text": chunk_str,
                "page_number": page_number,
                "strategy": ChunkingStrategy.SEMANTIC.value
            })

        return chunks


class ParentChildChunker:
    """
    Parent-Child Chunking (Architecture §7 Stage 1):
    Parent chunk: 2048 characters (context reading)
    Child chunk: 256 characters (fine-grained semantic indexing).
    """
    def __init__(self, parent_size: int = 2048, child_size: int = 256, child_overlap: int = 40):
        self.parent_size = parent_size
        self.child_size = child_size
        self.child_overlap = child_overlap

    def chunk(self, text: str, page_number: Optional[int] = None) -> List[Dict[str, Any]]:
        if not text:
            return []

        chunks = []
        # 1. Create Parent Chunks
        parent_start = 0
        parent_idx = 0

        while parent_start < len(text):
            parent_end = min(parent_start + self.parent_size, len(text))
            parent_text = text[parent_start:parent_end].strip()

            if parent_text:
                # 2. Subdivide parent into smaller child chunks
                child_start = 0
                while child_start < len(parent_text):
                    child_end = min(child_start + self.child_size, len(parent_text))
                    child_text = parent_text[child_start:child_end].strip()

                    if child_text:
                        chunks.append({
                            "text": child_text,
                            "parent_text": parent_text,
                            "parent_idx": parent_idx,
                            "page_number": page_number,
                            "strategy": ChunkingStrategy.PARENT_CHILD.value
                        })

                    child_start += (self.child_size - self.child_overlap)

                parent_idx += 1

            parent_start = parent_end

        return chunks


class StructuralChunker:
    """Structural Chunking: Markdown/HTML header-based section extraction (#, ##, ###)."""
    def chunk(self, text: str, page_number: Optional[int] = None) -> List[Dict[str, Any]]:
        if not text:
            return []

        # Split by markdown header boundaries
        sections = re.split(r"(?m)^(#{1,4}\s+.+)$", text)
        chunks = []
        current_header = "Introduction"
        current_body = ""

        for part in sections:
            part = part.strip()
            if not part:
                continue
            if part.startswith("#"):
                if current_body:
                    chunks.append({
                        "text": f"{current_header}\n{current_body}".strip(),
                        "section_heading": current_header,
                        "page_number": page_number,
                        "strategy": ChunkingStrategy.STRUCTURAL.value
                    })
                    current_body = ""
                current_header = part
            else:
                current_body = f"{current_body}\n{part}".strip()

        if current_body:
            chunks.append({
                "text": f"{current_header}\n{current_body}".strip(),
                "section_heading": current_header,
                "page_number": page_number,
                "strategy": ChunkingStrategy.STRUCTURAL.value
            })

        # Fallback to recursive chunker if no structural headings found
        if not chunks:
            return RecursiveCharacterChunker().chunk(text, page_number)

        return chunks


class ChunkingEngine:
    """
    Adaptive Chunking Engine (Architecture §7 Stage 1 & Rules §2):
    Dispatches to the appropriate chunking strategy based on file type and document structure:
    - Reports / PDFs: Parent-Child Chunking
    - Technical Docs / TXT / DOCX: Semantic Chunking
    - HTML / Markdown: Structural Chunking
    """
    def __init__(self):
        self.fixed_chunker = FixedTokenChunker()
        self.recursive_chunker = RecursiveCharacterChunker()
        self.semantic_chunker = SemanticChunker()
        self.parent_child_chunker = ParentChildChunker()
        self.structural_chunker = StructuralChunker()

    def chunk_document(
        self,
        pages: List[Dict[str, Any]],
        file_type: str,
        strategy: Optional[ChunkingStrategy] = None
    ) -> List[Dict[str, Any]]:
        ft = file_type.lower()
        all_chunks: List[Dict[str, Any]] = []

        for section in pages:
            text = section.get("text", "")
            page_num = section.get("page_number")

            if not text:
                continue

            # Determine strategy
            if strategy == ChunkingStrategy.PARENT_CHILD or (strategy is None and ft == "pdf"):
                chunks = self.parent_child_chunker.chunk(text, page_num)
            elif strategy == ChunkingStrategy.STRUCTURAL or (strategy is None and ft in ["md", "markdown", "html", "htm", "xml"]):
                chunks = self.structural_chunker.chunk(text, page_num)
            elif strategy == ChunkingStrategy.SEMANTIC or (strategy is None and ft in ["docx", "doc", "txt"]):
                chunks = self.semantic_chunker.chunk(text, page_num)
            elif strategy == ChunkingStrategy.FIXED_TOKEN:
                chunks = self.fixed_chunker.chunk(text, page_num)
            else:
                chunks = self.recursive_chunker.chunk(text, page_num)

            all_chunks.extend(chunks)

        return all_chunks


# Global chunking engine instance
chunking_engine = ChunkingEngine()
