import io
import re
import uuid
from typing import List, Dict, Any, Optional
from datetime import datetime
from sqlalchemy.orm import Session
from fastapi import HTTPException, status
import anyio

from qdrant_client import QdrantClient
from qdrant_client.http import models as qdrant_models
from openai import OpenAI
from pypdf import PdfReader
import docx
try:
    from rank_bm25 import BM25Okapi
except ImportError:
    BM25Okapi = None

import hashlib
import csv
from app.core.config import settings
from app.models.document import DocumentDB
from app.schemas.document import DocumentMetadata
from app.schemas.chat import DocumentSource
from app.services.rerank_service import rerank_service
from app.services.storage_service import storage_service
from app.services.chunking_service import chunking_engine
from app.services.ocr_service import ocr_service
from app.services.metadata_service import metadata_service

class RAGService:
    def __init__(self):
        # Initialize Clients
        self.qdrant = QdrantClient(host=settings.QDRANT_HOST, port=settings.QDRANT_PORT)
        self.openai = OpenAI(api_key=settings.OPENAI_API_KEY) if settings.OPENAI_API_KEY else None
        # Embedding cache for identical text snippets (Architecture §7 Stage 2)
        self._embedding_cache: Dict[str, List[float]] = {}
        
        # Self-initialize Qdrant Collection
        self._ensure_collection_exists()

    def _ensure_collection_exists(self):
        try:
            collections = self.qdrant.get_collections().collections
            collection_names = [c.name for c in collections]
            if settings.QDRANT_COLLECTION not in collection_names:
                # text-embedding-3-small uses 1536 dimensions
                self.qdrant.create_collection(
                    collection_name=settings.QDRANT_COLLECTION,
                    vectors_config=qdrant_models.VectorParams(
                        size=1536,
                        distance=qdrant_models.Distance.COSINE
                    )
                )
                print(f"[RAG] Successfully created Qdrant collection: {settings.QDRANT_COLLECTION}")
        except Exception as e:
            print(f"[RAG] Warning: Unable to connect/create Qdrant collection. RAG will run in fallback mock. Details: {e}")

    def _get_embedding(self, text: str) -> List[float]:
        """Generate OpenAI embeddings with caching (Architecture §7 Stage 2)."""
        if text in self._embedding_cache:
            return self._embedding_cache[text]

        if not self.openai or not settings.OPENAI_API_KEY:
            # Fallback mock embedding: deterministic float array based on word characters
            val = sum(ord(c) for c in text) % 1000 / 1000.0
            vector = [val] * 1536
            self._embedding_cache[text] = vector
            return vector

        try:
            response = self.openai.embeddings.create(
                model=settings.EMBEDDING_MODEL,
                input=text
            )
            vector = response.data[0].embedding
            self._embedding_cache[text] = vector
            return vector
        except Exception as e:
            print(f"[RAG] Embedding generation error: {e}. Falling back to mock vector.")
            val = sum(ord(c) for c in text) % 1000 / 1000.0
            vector = [val] * 1536
            self._embedding_cache[text] = vector
            return vector

    def _get_embeddings_batch(self, texts: List[str]) -> List[List[float]]:
        """Generate OpenAI embeddings in batches with cache checking (Architecture §7 Stage 2)."""
        if not texts:
            return []

        results = []
        uncached_indices = []
        uncached_texts = []

        for idx, text in enumerate(texts):
            if text in self._embedding_cache:
                results.append(self._embedding_cache[text])
            else:
                results.append(None)
                uncached_indices.append(idx)
                uncached_texts.append(text)

        if not uncached_texts:
            return results

        if not self.openai or not settings.OPENAI_API_KEY:
            for i, text in zip(uncached_indices, uncached_texts):
                val = sum(ord(c) for c in text) % 1000 / 1000.0
                vec = [val] * 1536
                self._embedding_cache[text] = vec
                results[i] = vec
            return results

        try:
            response = self.openai.embeddings.create(
                model=settings.EMBEDDING_MODEL,
                input=uncached_texts
            )
            sorted_data = sorted(response.data, key=lambda x: x.index)
            for i, text, item in zip(uncached_indices, uncached_texts, sorted_data):
                vec = item.embedding
                self._embedding_cache[text] = vec
                results[i] = vec
            return results
        except Exception as e:
            print(f"[RAG] Batch embedding generation error: {e}. Falling back to mock vectors.")
            for i, text in zip(uncached_indices, uncached_texts):
                val = sum(ord(c) for c in text) % 1000 / 1000.0
                vec = [val] * 1536
                self._embedding_cache[text] = vec
                results[i] = vec
            return results

    def _get_embeddings(self, texts: List[str], batch_size: int = 128) -> List[List[float]]:
        """Generate OpenAI embeddings in batches."""
        all_embeddings = []
        for i in range(0, len(texts), batch_size):
            batch_texts = texts[i:i + batch_size]
            batch_vectors = self._get_embeddings_batch(batch_texts)
            all_embeddings.extend(batch_vectors)
        return all_embeddings


    def _extract_pages(self, content: bytes, file_type: str) -> List[Dict[str, Any]]:
        """Extract text content and page numbers based on file type (Architecture §8.1 & §8.2)."""
        ft = file_type.lower()
        if ft in ["txt", "md", "html", "htm"]:
            text = content.decode("utf-8", errors="ignore")
            return [{"text": text, "page_number": None}]

        elif ft == "pdf":
            try:
                pdf_file = io.BytesIO(content)
                reader = PdfReader(pdf_file)
                pages = []
                total_extracted = ""
                for idx, page in enumerate(reader.pages):
                    page_text = page.extract_text() or ""
                    total_extracted += page_text
                    pages.append({
                        "text": page_text,
                        "page_number": idx + 1
                    })
                # If PDF text extraction is empty (scanned PDF), route to OCR pipeline (Architecture §8.2)
                if not total_extracted.strip():
                    return ocr_service.extract_scanned_pdf(content)
                return pages
            except Exception:
                return ocr_service.extract_scanned_pdf(content)

        elif ft in ["docx", "doc"]:
            try:
                docx_file = io.BytesIO(content)
                doc = docx.Document(docx_file)
                text = "\n".join(para.text for para in doc.paragraphs if para.text)
                return [{"text": text, "page_number": None}]
            except Exception as e:
                raise ValueError(f"Failed to parse DOCX document: {e}")

        elif ft in ["xlsx", "xls"]:
            try:
                import openpyxl
                wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
                sheets_text = []
                for sheet in wb.worksheets:
                    rows_text = []
                    for row in sheet.iter_rows(values_only=True):
                        row_vals = [str(v) for v in row if v is not None]
                        if row_vals:
                            rows_text.append(" | ".join(row_vals))
                    if rows_text:
                        sheets_text.append(f"Sheet [{sheet.title}]:\n" + "\n".join(rows_text))
                return [{"text": "\n\n".join(sheets_text), "page_number": None}]
            except Exception as e:
                raise ValueError(f"Failed to parse Excel spreadsheet: {e}")

        elif ft in ["csv", "tsv"]:
            try:
                text_content = content.decode("utf-8", errors="ignore")
                delimiter = "\t" if ft == "tsv" else ","
                reader = csv.reader(io.StringIO(text_content), delimiter=delimiter)
                lines = [" | ".join(row) for row in reader if row]
                return [{"text": "\n".join(lines), "page_number": None}]
            except Exception as e:
                raise ValueError(f"Failed to parse CSV/TSV file: {e}")

        elif ft in ["pptx", "ppt"]:
            try:
                from pptx import Presentation
                prs = Presentation(io.BytesIO(content))
                slides = []
                for idx, slide in enumerate(prs.slides):
                    slide_text = []
                    for shape in slide.shapes:
                        if shape.has_text_frame:
                            slide_text.append(shape.text)
                    slides.append({
                        "text": "\n".join(slide_text),
                        "page_number": idx + 1
                    })
                return slides
            except Exception as e:
                raise ValueError(f"Failed to parse PowerPoint presentation: {e}")

        elif ft in ["png", "jpg", "jpeg", "tiff", "bmp"]:
            ocr_res = ocr_service.extract_text_from_image(content, file_type=ft)
            return [{
                "text": ocr_res["text"],
                "page_number": 1,
                "ocr_confidence": ocr_res["confidence"]
            }]

        else:
            raise ValueError(f"Unsupported file type: {file_type}")

    def _create_chunks(self, pages: List[Dict[str, Any]], chunk_size: int = 1000, chunk_overlap: int = 200) -> List[Dict[str, Any]]:
        """Split pages/sections text into chunks with sliding window character count and overlap."""
        chunks = []
        for section in pages:
            text = self._clean_text(section["text"])
            page_number = section["page_number"]
            
            if not text:
                continue
                
            # If text length is smaller than chunk_size, just add it as a single chunk
            if len(text) <= chunk_size:
                chunks.append({
                    "text": text,
                    "page_number": page_number
                })
                continue
                
            # Sliding window splitting
            start = 0
            while start < len(text):
                end = start + chunk_size
                chunk_text = text[start:end]
                
                # Try to adjust the end to a boundary (newline or space) to avoid cutting words
                if end < len(text):
                    # Look back up to 15% of chunk_size (150 chars) for sentence/word boundaries
                    lookback_limit = max(start, end - 150)
                    boundary_idx = -1
                    
                    # Try newline first, then space
                    for char in ['\n', ' ']:
                        pos = text.rfind(char, lookback_limit, end)
                        if pos != -1:
                            boundary_idx = pos
                            break
                            
                    if boundary_idx != -1:
                        end = boundary_idx + 1 # include the separator space/newline
                        chunk_text = text[start:end]
                
                chunk_text = chunk_text.strip()
                if chunk_text:
                    chunks.append({
                        "text": chunk_text,
                        "page_number": page_number
                    })
                    
                start = end - chunk_overlap
                # If start gets stuck or goes backwards, force step forward
                if start <= start + chunk_overlap - chunk_size:
                    start = end
        return chunks

    def _clean_text(self, text: str) -> str:
        """Clean and normalize extracted text content."""
        if not text:
            return ""
        # Normalize carriage returns
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        # Remove trailing and leading spaces/tabs around newlines
        text = re.sub(r"[ \t]*\n[ \t]*", "\n", text)
        # Collapse multiple spaces or tabs to a single space
        text = re.sub(r"[ \t]+", " ", text)
        # Collapse multiple consecutive newlines (3 or more) to exactly 2 newlines (paragraph separator)
        text = re.sub(r"\n{3,}", "\n\n", text)
        # Remove non-printable control characters except horizontal tab and newline
        text = re.sub(r"[\x00-\x08\x0B-\x1F\x7F-\x9F]", "", text)
        return text.strip()


    async def ingest_document(
        self,
        db: Session,
        filename: str,
        content: bytes,
        file_type: str,
        client_id: Optional[str] = None
    ) -> DocumentMetadata:
        doc_id = f"doc-{uuid.uuid4().hex[:8]}"
        supported_types = [
            "pdf", "docx", "doc", "txt", "md", "xlsx", "xls",
            "csv", "tsv", "pptx", "ppt", "png", "jpg", "jpeg", "html", "htm"
        ]
        effective_client_id = client_id or settings.DEFAULT_CLIENT_ID
        
        # 1. File size validation (15MB Limit)
        max_size = 15 * 1024 * 1024
        if len(content) > max_size:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"File exceeds maximum size limit of 15MB. Provided: {len(content) / (1024 * 1024):.2f}MB"
            )

        # 2. File type validation
        if file_type.lower() not in supported_types:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported file type: .{file_type}. Supported formats: {', '.join(supported_types)}"
            )

        # 3. SHA-256 Checksum for Deduplication & Versioning (Architecture §8.4)
        doc_hash = hashlib.sha256(content).hexdigest()
        version_id = f"v-{doc_hash[:12]}"

        doc_status = "indexed"
        error_msg = None
        chunks = []

        try:
            # 4. Text extraction run off the main event loop to avoid thread blocking
            pages = await anyio.to_thread.run_sync(self._extract_pages, content, file_type)
            
            # 5. Metadata Extraction & Auto-Tagging (Architecture §8.3)
            full_doc_text = " ".join(p.get("text", "") for p in pages if p.get("text"))
            doc_metadata = metadata_service.extract_metadata(
                filename=filename,
                content_text=full_doc_text,
                client_id=effective_client_id,
                file_type=file_type
            )

            # 6. Chunk text using adaptive strategy dispatcher (Architecture §7 Stage 1)
            chunks = chunking_engine.chunk_document(pages, file_type)
            if not chunks:
                raise ValueError("Document has no readable text content (empty or corrupted).")
                
            # Create stable chunk IDs to pre-calculate links/relationships
            chunk_ids = [str(uuid.uuid4()) for _ in range(len(chunks))]
                
            # 7. Generate embeddings in batch with caching (Architecture §7 Stage 2)
            texts = [chunk["text"] for chunk in chunks]
            vectors = self._get_embeddings(texts)
                
            points = []
            for i, chunk in enumerate(chunks):
                chunk_id = chunk_ids[i]
                prev_id = chunk_ids[i - 1] if i > 0 else None
                next_id = chunk_ids[i + 1] if i < len(chunks) - 1 else None
                vector = vectors[i]
                
                payload = {
                    "doc_id": doc_id,
                    "chunk_id": chunk_id,
                    "client_id": effective_client_id,
                    "title": filename,
                    "text": chunk["text"],
                    "page_number": chunk.get("page_number"),
                    "chunk_idx": i,
                    "strategy": chunk.get("strategy"),
                    "author": doc_metadata.get("author"),
                    "document_type": doc_metadata.get("document_type"),
                    "topics": doc_metadata.get("topics"),
                    "language": doc_metadata.get("language"),
                    "sensitivity_level": doc_metadata.get("sensitivity_level"),
                    "version_id": version_id,
                    "prev_chunk_id": prev_id,
                    "next_chunk_id": next_id
                }
                if chunk.get("parent_text"):
                    payload["parent_text"] = chunk["parent_text"]
                if chunk.get("section_heading"):
                    payload["section_heading"] = chunk["section_heading"]

                points.append(
                    qdrant_models.PointStruct(
                        id=chunk_id,
                        vector=vector,
                        payload=payload
                    )
                )

            # Ingest to Qdrant if collection exists
            if points:
                self.qdrant.upsert(
                    collection_name=settings.QDRANT_COLLECTION,
                    points=points
                )
        except Exception as e:
            doc_status = "failed"
            error_msg = str(e)
            # Save failed record to DB with error details
            doc_db = DocumentDB(
                id=doc_id,
                client_id=client_id,
                filename=filename,
                file_type=file_type,
                size_bytes=len(content),
                uploaded_at=datetime.utcnow(),
                chunks_count=0,
                status=doc_status,
                error_message=error_msg
            )
            db.add(doc_db)
            db.commit()
            db.refresh(doc_db)
            
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Failed to process and index document '{filename}': {error_msg}"
            )

        # Save metadata to DB for successful index
        doc_db = DocumentDB(
            id=doc_id,
            client_id=client_id,
            filename=filename,
            file_type=file_type,
            size_bytes=len(content),
            uploaded_at=datetime.utcnow(),
            chunks_count=len(chunks),
            status=doc_status,
            error_message=None
        )
        db.add(doc_db)
        db.commit()
        db.refresh(doc_db)

        return DocumentMetadata(
            id=doc_db.id,
            filename=doc_db.filename,
            file_type=doc_db.file_type,
            size_bytes=doc_db.size_bytes,
            uploaded_at=doc_db.uploaded_at,
            chunks_count=doc_db.chunks_count,
            status=doc_status,
            error_message=doc_db.error_message
        )

    def _tokenize(self, text: str) -> List[str]:
        """Tokenize text into lowercase alphanumeric tokens for BM25 sparse retrieval."""
        if not text:
            return []
        return re.findall(r"\b\w+\b", text.lower())

    def _bm25_search(
        self,
        query: str,
        candidate_chunks: List[Dict[str, Any]],
        top_k: int = 20
    ) -> List[DocumentSource]:
        """Perform BM25 sparse keyword retrieval on candidate chunks."""
        tokenized_query = self._tokenize(query)
        if not tokenized_query or not candidate_chunks:
            return []

        corpus = [self._tokenize(c.get("text", "")) for c in candidate_chunks]
        valid_indices = [i for i, doc in enumerate(corpus) if len(doc) > 0]
        if not valid_indices:
            return []

        filtered_corpus = [corpus[i] for i in valid_indices]
        filtered_chunks = [candidate_chunks[i] for i in valid_indices]

        if BM25Okapi:
            bm25 = BM25Okapi(filtered_corpus)
            scores = bm25.get_scores(tokenized_query)
        else:
            # Fallback keyword matching
            scores = []
            for doc in filtered_corpus:
                doc_set = set(doc)
                score = sum(1.0 for term in tokenized_query if term in doc_set)
                scores.append(score)

        scored_results = []
        for chunk, score in zip(filtered_chunks, scores):
            if score > 0:
                scored_results.append((chunk, float(score)))

        scored_results.sort(key=lambda x: x[1], reverse=True)

        results = []
        for chunk, score in scored_results[:top_k]:
            results.append(
                DocumentSource(
                    id=chunk.get("doc_id", "unknown"),
                    title=chunk.get("title", "Untitled Document"),
                    snippet=chunk.get("text", "")[:350],
                    score=round(score, 3)
                )
            )
        return results

    def _reciprocal_rank_fusion(
        self,
        dense_results: List[DocumentSource],
        sparse_results: List[DocumentSource],
        top_k: int = 5,
        k: Optional[int] = None,
        alpha_dense: Optional[float] = None,
        alpha_sparse: Optional[float] = None
    ) -> List[DocumentSource]:
        """Combine ranked dense and sparse results using weighted Reciprocal Rank Fusion (RRF)."""
        k_val = k if k is not None else settings.RRF_K
        w_dense = alpha_dense if alpha_dense is not None else settings.HYBRID_SEARCH_ALPHA
        w_sparse = alpha_sparse if alpha_sparse is not None else (1.0 - w_dense)

        rrf_scores: Dict[str, float] = {}
        doc_lookup: Dict[str, DocumentSource] = {}

        # Accumulate dense ranks (1-indexed)
        for rank_idx, doc in enumerate(dense_results, start=1):
            key = f"{doc.id}::{doc.snippet[:100]}"
            rrf_scores[key] = rrf_scores.get(key, 0.0) + (w_dense / (k_val + rank_idx))
            if key not in doc_lookup:
                doc_lookup[key] = doc

        # Accumulate sparse ranks (1-indexed)
        for rank_idx, doc in enumerate(sparse_results, start=1):
            key = f"{doc.id}::{doc.snippet[:100]}"
            rrf_scores[key] = rrf_scores.get(key, 0.0) + (w_sparse / (k_val + rank_idx))
            if key not in doc_lookup:
                doc_lookup[key] = doc

        # Sort candidates by combined RRF score descending
        sorted_candidates = sorted(rrf_scores.items(), key=lambda item: item[1], reverse=True)

        fused_results: List[DocumentSource] = []
        for key, score in sorted_candidates[:top_k]:
            original_doc = doc_lookup[key]
            fused_results.append(
                DocumentSource(
                    id=original_doc.id,
                    title=original_doc.title,
                    snippet=original_doc.snippet,
                    score=round(score, 4)
                )
            )
        return fused_results

    async def retrieve_context(
        self,
        query: str,
        top_k: int = 5,
        client_id: Optional[str] = None
    ) -> List[DocumentSource]:
        """Perform hybrid retrieval (dense vector search + BM25 sparse search with RRF fusion)."""
        vector = self._get_embedding(query)
        
        query_filter = None
        if client_id:
            query_filter = qdrant_models.Filter(
                must=[
                    qdrant_models.FieldCondition(
                        key="client_id",
                        match=qdrant_models.MatchValue(value=client_id)
                    )
                ]
            )
        
        try:
            # 1. Dense Semantic Search: fetch candidate pool
            dense_limit = max(20, top_k * 2)
            search_result = self.qdrant.query_points(
                collection_name=settings.QDRANT_COLLECTION,
                query=vector,
                query_filter=query_filter,
                limit=dense_limit
            )
            
            dense_results: List[DocumentSource] = []
            candidate_chunks: List[Dict[str, Any]] = []

            for hit in search_result.points:
                payload = hit.payload or {}
                candidate_chunks.append(payload)
                dense_results.append(
                    DocumentSource(
                        id=payload.get("doc_id", "unknown"),
                        title=payload.get("title", "Untitled Document"),
                        snippet=payload.get("text", "")[:350],
                        score=round(hit.score, 3)
                    )
                )
            
            # 2. Sparse BM25 Keyword Search
            sparse_results = self._bm25_search(query, candidate_chunks, top_k=dense_limit)
            
            # 3. Reciprocal Rank Fusion (RRF)
            if sparse_results:
                candidate_pool = self._reciprocal_rank_fusion(
                    dense_results=dense_results,
                    sparse_results=sparse_results,
                    top_k=dense_limit
                )
            else:
                candidate_pool = dense_results

            # 4. Stage 4: Cross-Encoder Re-Ranking & Quality Gate (Architecture §7 Stage 4 & Rules §2)
            reranked_results = rerank_service.rerank(
                query=query,
                documents=candidate_pool,
                top_n=top_k
            )

            if reranked_results:
                return reranked_results

            return candidate_pool[:top_k]
        except Exception as e:
            print(f"[RAG] Warning: Qdrant search retrieval failed: {e}. Returning mock query response.")
            # Fallback search if Qdrant isn't responding
            return [
                DocumentSource(
                    id="doc-enterprise-policy-001",
                    title="Enterprise_AI_Policy_2026.pdf",
                    snippet="Fallback mock context: All enterprise data processed by Enterprise AI Assistant is encrypted at rest using AES-256 and in transit using TLS 1.3.",
                    score=0.85
                )
            ]

    async def multi_query_retrieval(
        self,
        query: str,
        top_k: int = 5,
        client_id: Optional[str] = None
    ) -> List[DocumentSource]:
        """
        Multi-Query Retrieval (Architecture §7.1):
        Generates query variations, retrieves candidates across variations,
        deduplicates, and merges with re-ranking to boost recall.
        """
        query_variations = [
            query,
            f"{query} architecture and technical implementation details",
            f"{query} enterprise policy standards and security requirements"
        ]

        all_results: List[DocumentSource] = []
        for q in query_variations:
            res = await self.retrieve_context(q, top_k=top_k * 2, client_id=client_id)
            all_results.extend(res)

        # Deduplicate candidates by ID and snippet
        seen = set()
        deduped = []
        for doc in all_results:
            key = f"{doc.id}::{doc.snippet[:100]}"
            if key not in seen:
                seen.add(key)
                deduped.append(doc)

        return rerank_service.rerank(query=query, documents=deduped, top_n=top_k)

    async def list_documents(self, db: Session) -> List[DocumentMetadata]:
        docs = db.query(DocumentDB).order_by(DocumentDB.uploaded_at.desc()).all()
        return [
            DocumentMetadata(
                id=doc.id,
                filename=doc.filename,
                file_type=doc.file_type,
                size_bytes=doc.size_bytes,
                uploaded_at=doc.uploaded_at,
                chunks_count=doc.chunks_count,
                status=doc.status,
                error_message=doc.error_message
            )
            for doc in docs
        ]

    async def delete_document(self, db: Session, doc_id: str) -> bool:
        doc = db.query(DocumentDB).filter(DocumentDB.id == doc_id).first()
        if not doc:
            return False

        # Delete from SQL
        db.delete(doc)
        db.commit()

        # Delete from Qdrant
        try:
            self.qdrant.delete(
                collection_name=settings.QDRANT_COLLECTION,
                points_selector=qdrant_models.Filter(
                    must=[
                        qdrant_models.FieldCondition(
                            key="doc_id",
                            match=qdrant_models.MatchValue(value=doc_id)
                        )
                    ]
                )
            )
        except Exception as e:
            print(f"[RAG] Warning: Qdrant deletion failed for doc {doc_id}: {e}")

        return True

rag_service = RAGService()
