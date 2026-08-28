import os
import sys
import io
from unittest.mock import MagicMock, patch
import pytest
from sqlalchemy.orm import Session

# Add backend to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from app.core.config import settings
from app.services.ocr_service import OCRService, ocr_service
from app.services.metadata_service import MetadataService, metadata_service
from app.services.rag_service import rag_service


# ---------------------------------------------------------------------------
# 1. Multi-Format Parsers Tests (Architecture §8.1)
# ---------------------------------------------------------------------------

def test_csv_parser_tabular_extraction():
    """Verify CSV parser extracts tabular rows into structured delimited text."""
    csv_content = b"Department,Budget,Lead\nEngineering,1500000,Alice\nProduct,800000,Bob"
    pages = rag_service._extract_pages(csv_content, file_type="csv")
    assert len(pages) == 1
    assert "Engineering | 1500000 | Alice" in pages[0]["text"]
    assert "Product | 800000 | Bob" in pages[0]["text"]


def test_excel_xlsx_parser_extraction():
    """Verify Excel XLSX parser extracts sheets and cell contents."""
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Q3 Financials"
    ws.append(["Metric", "Q3 Target", "Q3 Actual"])
    ws.append(["ARR", "$10M", "$11.2M"])
    
    excel_io = io.BytesIO()
    wb.save(excel_io)
    excel_bytes = excel_io.getvalue()

    pages = rag_service._extract_pages(excel_bytes, file_type="xlsx")
    assert len(pages) == 1
    assert "Sheet [Q3 Financials]" in pages[0]["text"]
    assert "ARR | $10M | $11.2M" in pages[0]["text"]


def test_pptx_parser_slide_extraction():
    """Verify PowerPoint PPTX parser extracts text per slide."""
    from pptx import Presentation
    prs = Presentation()
    slide_layout = prs.slide_layouts[0]
    slide = prs.slides.add_slide(slide_layout)
    slide.shapes.title.text = "Enterprise AI Architecture"
    slide.placeholders[1].text = "Hybrid Search and RBAC Security"

    pptx_io = io.BytesIO()
    prs.save(pptx_io)
    pptx_bytes = pptx_io.getvalue()

    pages = rag_service._extract_pages(pptx_bytes, file_type="pptx")
    assert len(pages) == 1
    assert "Enterprise AI Architecture" in pages[0]["text"]
    assert "Hybrid Search and RBAC Security" in pages[0]["text"]


# ---------------------------------------------------------------------------
# 2. OCR Pipeline Tests (Architecture §8.2)
# ---------------------------------------------------------------------------

def test_ocr_service_image_extraction():
    """Verify OCR pipeline extracts text from image binaries with confidence scores."""
    service = OCRService()
    dummy_image = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR Mock Scanned Invoice PNG Image Data"
    result = service.extract_text_from_image(dummy_image, file_type="png")
    assert "text" in result
    assert "confidence" in result
    assert "engine" in result
    assert result["confidence"] > 0.0


def test_scanned_pdf_ocr_routing():
    """Verify scanned PDF without embedded text routes to OCR pipeline."""
    try:
        import fitz
        doc = fitz.open()
        # Add page without text (scanned image placeholder)
        doc.new_page()
        valid_scanned_pdf = doc.tobytes()
        doc.close()
    except Exception:
        pytest.skip("PyMuPDF not available")

    with patch.object(ocr_service, "extract_scanned_pdf") as mock_ocr:
        mock_ocr.return_value = [{"text": "Scanned Invoice OCR Text Content", "page_number": 1, "ocr_confidence": 0.95}]
        pages = rag_service._extract_pages(valid_scanned_pdf, file_type="pdf")
        assert len(pages) >= 1
        assert "text" in pages[0]
        assert mock_ocr.called



# ---------------------------------------------------------------------------
# 3. Metadata Extraction & Auto-Tagging Tests (Architecture §8.3)
# ---------------------------------------------------------------------------

def test_metadata_extraction_full_schema():
    """Verify metadata auto-tagging extracts all 10 schema fields."""
    sample_text = (
        "# Enterprise Security Policy 2026\n"
        "Author: Chief Information Security Officer\n"
        "This document describes enterprise encryption standards using TLS 1.3 and AES-256. "
        "Strictly confidential and proprietary to Globex Corp. All employees must adhere to RBAC access control."
    )

    meta = metadata_service.extract_metadata(
        filename="Security_Policy_2026.pdf",
        content_text=sample_text,
        client_id="client-globex",
        file_type="pdf"
    )

    # Check all 10 schema attributes
    assert meta["title"] == "Enterprise Security Policy 2026"
    assert meta["author"] == "Chief Information Security Officer"
    assert meta["client_id"] == "client-globex"
    assert meta["document_type"] == "policy_document"
    assert "security" in meta["topics"] or "encryption" in meta["topics"]
    assert meta["language"] == "en"
    assert meta["sensitivity_level"] in ["confidential", "restricted", "internal"]
    assert len(meta["summary"]) > 20
    assert len(meta["key_entities"]) > 0
    assert "creation_date" in meta


# ---------------------------------------------------------------------------
# 4. SHA-256 Deduplication & Versioning Tests (Architecture §8.4)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_document_ingestion_with_versioning_and_metadata():
    """Verify ingest_document attaches version_id, SHA-256 checksum, and metadata to Qdrant payload."""
    mock_db = MagicMock(spec=Session)
    mock_db.query.return_value.filter.return_value.first.return_value = None

    content = b"# Architecture Overview\nAuthor: Lead Architect\nFastAPI backend with Qdrant vector database."

    with patch.object(rag_service.qdrant, "upsert") as mock_upsert:
        meta = await rag_service.ingest_document(
            db=mock_db,
            filename="Architecture_Doc.md",
            content=content,
            file_type="md",
            client_id="client-test"
        )
        assert meta.filename == "Architecture_Doc.md"
        assert meta.file_type == "md"
        assert mock_upsert.called

        call_kwargs = mock_upsert.call_args[1]
        points = call_kwargs["points"]
        assert len(points) > 0
        point_payload = points[0].payload
        assert point_payload["client_id"] == "client-test"
        assert "version_id" in point_payload
        assert point_payload["version_id"].startswith("v-")
        assert "author" in point_payload
        assert "document_type" in point_payload
