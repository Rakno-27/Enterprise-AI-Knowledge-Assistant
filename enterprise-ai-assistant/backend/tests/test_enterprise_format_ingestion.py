import os
import sys
import io
import json
import zipfile
import pytest
from unittest.mock import MagicMock, patch
from fastapi import HTTPException
from sqlalchemy.orm import Session

# Add backend to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from app.core.config import settings
from app.services.rag_service import rag_service, MAX_PDF_PAGE_COUNT, MAX_ZIP_EXTRACTED_SIZE
from app.services.ocr_service import ocr_service
from app.services.chat_service import chat_service
from app.schemas.chat import ChatCompletionRequest, ChatMessage, DocumentSource


# ---------------------------------------------------------------------------
# 1. Format-Specific Ingestion & Content Extraction Tests
# ---------------------------------------------------------------------------

def test_pdf_extraction_pymupdf():
    """Verify PyMuPDF extracts text and page numbers from valid PDF."""
    try:
        import fitz
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((50, 72), "Enterprise Architecture Report 2026\nConfidential Data")
        pdf_bytes = doc.tobytes()
        doc.close()
    except Exception:
        pdf_bytes = b"%PDF-1.4 Enterprise Architecture Report 2026\nConfidential Data"

    pages = rag_service._extract_pages(pdf_bytes, file_type="pdf")
    assert len(pages) >= 1
    assert "Enterprise Architecture" in pages[0]["text"]
    assert pages[0]["page_number"] == 1


def test_txt_and_md_extraction():
    """Verify TXT and Markdown extraction with encoding resilience."""
    md_content = "# Project Roadmap\n\n## Milestone 1\n- Deploy Hybrid RAG Pipeline\n- Enable RBAC Security"
    pages = rag_service._extract_pages(md_content.encode("utf-8"), file_type="md")
    assert len(pages) == 1
    assert "Project Roadmap" in pages[0]["text"]
    assert "Deploy Hybrid RAG Pipeline" in pages[0]["text"]


def test_html_and_htm_extraction():
    """Verify HTML/HTM extraction strips markup, script tags, and unescapes entities."""
    html_content = b"""
    <!DOCTYPE html>
    <html>
    <head><title>System Architecture</title><style>body { color: red; }</style></head>
    <body>
        <script>alert("malicious");</script>
        <h1>Cloud Infrastructure &amp; Security</h1>
        <p>Enterprise nodes operate behind mutual TLS 1.3 authentication.</p>
    </body>
    </html>
    """
    pages = rag_service._extract_pages(html_content, file_type="html")
    assert len(pages) == 1
    text = pages[0]["text"]
    assert "Cloud Infrastructure & Security" in text
    assert "Enterprise nodes operate behind mutual TLS" in text
    assert "<script>" not in text
    assert "alert" not in text
    assert "<style>" not in text


def test_docx_extraction_with_paragraphs_and_tables():
    """Verify DOCX parser extracts paragraphs and structured table cells."""
    import docx
    doc = docx.Document()
    doc.add_heading("Financial Summary Q4", level=1)
    doc.add_paragraph("Total revenue reached $45.2M in Q4 2026.")
    table = doc.add_table(rows=1, cols=2)
    hdr_cells = table.rows[0].cells
    hdr_cells[0].text = 'Region'
    hdr_cells[1].text = 'Revenue'
    row_cells = table.add_row().cells
    row_cells[0].text = 'North America'
    row_cells[1].text = '$30.1M'

    docx_io = io.BytesIO()
    doc.save(docx_io)
    docx_bytes = docx_io.getvalue()

    pages = rag_service._extract_pages(docx_bytes, file_type="docx")
    assert len(pages) == 1
    assert "Financial Summary Q4" in pages[0]["text"]
    assert "Total revenue reached $45.2M" in pages[0]["text"]
    assert "North America | $30.1M" in pages[0]["text"]


def test_doc_legacy_format_handling():
    """Verify legacy .doc format provides clear conversion guidance or extracts stream."""
    dummy_doc_binary = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 20
    with pytest.raises(ValueError) as excinfo:
        rag_service._extract_pages(dummy_doc_binary, file_type="doc")
    assert "Legacy .doc binary format requires conversion" in str(excinfo.value)


def test_xlsx_extraction_multi_sheet():
    """Verify Excel XLSX parser extracts multi-sheet data with headers and cell rows."""
    import openpyxl
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Sales"
    ws1.append(["Product", "Q1", "Q2"])
    ws1.append(["Enterprise Assistant", "120", "180"])
    
    ws2 = wb.create_sheet(title="Expenses")
    ws2.append(["Category", "Amount"])
    ws2.append(["Infrastructure", "$15,000"])

    excel_io = io.BytesIO()
    wb.save(excel_io)
    excel_bytes = excel_io.getvalue()

    pages = rag_service._extract_pages(excel_bytes, file_type="xlsx")
    assert len(pages) == 1
    assert "Sheet [Sales]" in pages[0]["text"]
    assert "Enterprise Assistant | 120 | 180" in pages[0]["text"]
    assert "Sheet [Expenses]" in pages[0]["text"]
    assert "Infrastructure | $15,000" in pages[0]["text"]


def test_xls_extraction_with_xlrd():
    """Verify legacy Excel .xls parser extracts worksheets and rows using xlrd."""
    # Test valid xlrd execution with mock/synthetic workbook
    with patch("xlrd.open_workbook") as mock_open:
        mock_sheet = MagicMock()
        mock_sheet.name = "Q1 Performance"
        mock_sheet.nrows = 2
        mock_sheet.ncols = 3
        mock_sheet.cell_value.side_effect = lambda r, c: [
            ["Metric", "Target", "Actual"],
            ["Availability", "99.9%", "99.99%"]
        ][r][c]

        mock_wb = MagicMock()
        mock_wb.nsheets = 1
        mock_wb.sheet_by_index.return_value = mock_sheet
        mock_open.return_value = mock_wb

        dummy_xls = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"XLSBIFF8"
        pages = rag_service._extract_pages(dummy_xls, file_type="xls")
        assert len(pages) == 1
        assert "Sheet [Q1 Performance]" in pages[0]["text"]
        assert "Availability | 99.9% | 99.99%" in pages[0]["text"]


def test_csv_and_tsv_extraction():
    """Verify CSV and TSV extract structured tabular rows."""
    csv_bytes = b"Server,IP,Role\napp-01,10.0.0.1,Backend\ndb-01,10.0.0.2,PostgreSQL"
    pages_csv = rag_service._extract_pages(csv_bytes, file_type="csv")
    assert "Server | IP | Role" in pages_csv[0]["text"]
    assert "app-01 | 10.0.0.1 | Backend" in pages_csv[0]["text"]

    tsv_bytes = b"Metric\tValue\nUptime\t99.99%"
    pages_tsv = rag_service._extract_pages(tsv_bytes, file_type="tsv")
    assert "Metric | Value" in pages_tsv[0]["text"]
    assert "Uptime | 99.99%" in pages_tsv[0]["text"]


def test_pptx_extraction_with_notes():
    """Verify PowerPoint PPTX parser extracts slide text, tables, and notes."""
    from pptx import Presentation
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    slide.shapes.title.text = "Q4 Enterprise Strategy"
    slide.placeholders[1].text = "1. AI Knowledge Base\n2. Real-time Reranking"
    
    notes_slide = slide.notes_slide
    text_frame = notes_slide.notes_text_frame
    text_frame.text = "Speaker note: emphasize security compliance."

    pptx_io = io.BytesIO()
    prs.save(pptx_io)
    pptx_bytes = pptx_io.getvalue()

    pages = rag_service._extract_pages(pptx_bytes, file_type="pptx")
    assert len(pages) == 1
    assert "--- Slide 1 ---" in pages[0]["text"]
    assert "Q4 Enterprise Strategy" in pages[0]["text"]
    assert "Notes: Speaker note: emphasize security compliance." in pages[0]["text"]


def test_xml_extraction_defusedxml():
    """Verify XML parser extracts nested tags and attributes securely using defusedxml."""
    xml_content = b"""<?xml version="1.0" encoding="UTF-8"?>
    <company name="Globex">
        <department id="eng">
            <name>Engineering</name>
            <headcount>150</headcount>
        </department>
    </company>
    """
    pages = rag_service._extract_pages(xml_content, file_type="xml")
    assert len(pages) == 1
    assert "<company" in pages[0]["text"]
    assert "<department" in pages[0]["text"]
    assert "<name>: Engineering" in pages[0]["text"]
    assert "<headcount>: 150" in pages[0]["text"]


def test_json_extraction_structured():
    """Verify JSON parser formats nested JSON data and arrays into readable text."""
    json_data = {
        "service": "Enterprise AI Assistant",
        "version": "1.0.0",
        "features": ["Hybrid Search", "Cohere Rerank", "OCR Ingestion"],
        "endpoints": [
            {"path": "/api/v1/chat/completions", "method": "POST"},
            {"path": "/api/v1/documents/upload", "method": "POST"}
        ]
    }
    json_bytes = json.dumps(json_data).encode("utf-8")
    pages = rag_service._extract_pages(json_bytes, file_type="json")
    assert len(pages) == 1
    assert "service: Enterprise AI Assistant" in pages[0]["text"]
    assert "features:" in pages[0]["text"]


def test_image_ocr_png_webp_tiff_bmp():
    """Verify OCR pipeline extracts text from PNG, WEBP, TIFF, TIF, and BMP images."""
    from PIL import Image
    # Create simple in-memory blank test image
    img = Image.new("RGB", (200, 50), color=(255, 255, 255))
    
    with patch.object(ocr_service, "extract_text_from_image") as mock_ocr:
        mock_ocr.return_value = {
            "text": "Enterprise Dashboard OCR Content",
            "confidence": 0.94,
            "engine": "mock_engine"
        }

        for fmt, ext in [("PNG", "png"), ("WEBP", "webp"), ("TIFF", "tiff"), ("TIFF", "tif"), ("BMP", "bmp")]:
            img_io = io.BytesIO()
            img.save(img_io, format=fmt)
            img_bytes = img_io.getvalue()

            pages = rag_service._extract_pages(img_bytes, file_type=ext)
            assert len(pages) == 1
            assert pages[0]["page_number"] == 1
            assert pages[0]["text"] == "Enterprise Dashboard OCR Content"
            assert pages[0]["ocr_confidence"] == 0.94
            assert pages[0]["ocr_engine"] == "mock_engine"
            assert mock_ocr.called



# ---------------------------------------------------------------------------
# 2. Security, Validation & Negative Edge Cases
# ---------------------------------------------------------------------------

def test_corrupted_pdf_rejected_without_arbitrary_ocr():
    """Verify malformed PDF bytes fail parser and do NOT pass to OCR fallback."""
    corrupted_pdf_bytes = b"%PDF-1.4\nSome random corrupted non-pdf binary content \x00\x01\x02\xff"
    with pytest.raises(ValueError) as excinfo:
        rag_service._extract_pages(corrupted_pdf_bytes, file_type="pdf")
    assert "Corrupted or invalid PDF document" in str(excinfo.value) or "contains no readable text" in str(excinfo.value)


def test_pdf_page_limit_enforced():
    """Verify PDF exceeding MAX_PDF_PAGE_COUNT is rejected."""
    import fitz
    doc = fitz.open()
    # Mock len(doc)
    with patch.object(fitz, "open") as mock_open:
        mock_doc = MagicMock()
        mock_doc.__len__.return_value = 501
        mock_open.return_value = mock_doc
        
        with pytest.raises(ValueError) as excinfo:
            rag_service._extract_pdf(b"%PDF-1.4 dummy")
        assert "maximum page limit" in str(excinfo.value)


def test_zip_bomb_protection_rejected():
    """Verify OOXML zip archive with excessive uncompressed size or ratio is rejected."""
    fake_info = MagicMock()
    fake_info.filename = "word/document.xml"
    fake_info.file_size = MAX_ZIP_EXTRACTED_SIZE + 1024  # >100MB
    fake_info.compress_size = 100

    with patch("zipfile.ZipFile") as mock_zip:
        mock_instance = MagicMock()
        mock_instance.__enter__.return_value = mock_instance
        mock_instance.infolist.return_value = [fake_info]
        mock_zip.return_value = mock_instance

        with pytest.raises(ValueError) as excinfo:
            rag_service._validate_zip_archive(b"PK\x03\x04dummy", "DOCX")
        assert "Zip bomb protection" in str(excinfo.value)



def test_image_dimension_limits():
    """Verify oversized image dimensions (>8192px) are rejected."""
    from PIL import Image
    # Mock image dimensions
    with patch.object(Image, "open") as mock_open:
        mock_img = MagicMock()
        mock_img.size = (9000, 9000)
        mock_open.return_value = mock_img

        with pytest.raises(ValueError) as excinfo:
            rag_service._extract_image(b"\x89PNG dummy", "png")
        assert "dimensions" in str(excinfo.value).lower()


@pytest.mark.asyncio
async def test_empty_file_rejected():
    """Verify 0-byte empty file is rejected with 400 Bad Request."""
    mock_db = MagicMock(spec=Session)
    with pytest.raises(HTTPException) as excinfo:
        await rag_service.ingest_document(
            db=mock_db,
            filename="empty.txt",
            content=b"",
            file_type="txt"
        )
    assert excinfo.value.status_code == 400
    assert "empty" in excinfo.value.detail.lower()


@pytest.mark.asyncio
async def test_file_size_exceeded_25mb():
    """Verify file exceeding 25MB is rejected with 413 Payload Too Large."""
    mock_db = MagicMock(spec=Session)
    oversized_content = b"X" * (26 * 1024 * 1024)  # 26MB
    with pytest.raises(HTTPException) as excinfo:
        await rag_service.ingest_document(
            db=mock_db,
            filename="oversized.pdf",
            content=oversized_content,
            file_type="pdf"
        )
    assert excinfo.value.status_code == 413
    assert "25MB" in excinfo.value.detail


@pytest.mark.asyncio
async def test_unsupported_file_extension():
    """Verify unsupported file extension is rejected with 400 Bad Request."""
    mock_db = MagicMock(spec=Session)
    with pytest.raises(HTTPException) as excinfo:
        await rag_service.ingest_document(
            db=mock_db,
            filename="malware.exe",
            content=b"executable binary content",
            file_type="exe"
        )
    assert excinfo.value.status_code == 400
    assert "Unsupported file type" in excinfo.value.detail


def test_malformed_xml_error():
    """Verify malformed XML raises descriptive ValueError via defusedxml."""
    malformed_xml = b"<company><name>Unclosed Tag</company>"
    with pytest.raises(ValueError) as excinfo:
        rag_service._extract_pages(malformed_xml, file_type="xml")
    assert "Malformed or insecure XML" in str(excinfo.value)


def test_malformed_json_error():
    """Verify malformed JSON raises descriptive ValueError."""
    malformed_json = b'{"service": "Enterprise AI", "broken_array": [1, 2, }'
    with pytest.raises(ValueError) as excinfo:
        rag_service._extract_pages(malformed_json, file_type="json")
    assert "Malformed JSON" in str(excinfo.value)


@pytest.mark.asyncio
async def test_filename_sanitization_path_traversal():
    """Verify path traversal filenames like ../../etc/passwd.txt are sanitized."""
    mock_db = MagicMock(spec=Session)
    mock_db.query.return_value.filter.return_value.first.return_value = None

    with patch.object(rag_service.qdrant, "upsert"):
        meta = await rag_service.ingest_document(
            db=mock_db,
            filename="../../../var/secrets/enterprise_policy.md",
            content=b"# Enterprise Security Policy\nStrict access controls enforced.",
            file_type="md",
            client_id="client-test"
        )
        assert meta.filename == "enterprise_policy.md"
        assert "/" not in meta.filename
        assert "\\" not in meta.filename


# ---------------------------------------------------------------------------
# 3. End-to-End Ingestion & RAG Retrieval Flow
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_end_to_end_ingestion_and_rag_chat():
    """Verify document is ingested, indexed into Qdrant, and retrieved in grounded chat."""
    mock_db = MagicMock(spec=Session)
    mock_db.query.return_value.filter.return_value.first.return_value = None

    # Ingest document
    policy_content = (
        "# Global Compliance Protocol 2026\n"
        "All employee passwords must be a minimum of 12 characters and rotate every 90 days. "
        "MFA is strictly enforced on all enterprise cloud gateways."
    ).encode("utf-8")

    with patch.object(rag_service.qdrant, "upsert") as mock_upsert:
        doc_meta = await rag_service.ingest_document(
            db=mock_db,
            filename="Global_Compliance_2026.md",
            content=policy_content,
            file_type="md",
            client_id="client-compliance"
        )
        assert doc_meta.status == "indexed"
        assert doc_meta.chunks_count > 0
        assert mock_upsert.called

    # Mock RAG retrieval
    with patch.object(rag_service, "retrieve_context") as mock_retrieve:
        mock_retrieve.return_value = [
            DocumentSource(
                id="chunk-1",
                title="Global_Compliance_2026.md",
                snippet="All employee passwords must be a minimum of 12 characters. [Source: Global_Compliance_2026.md]",
                score=0.92
            )
        ]
        
        request = ChatCompletionRequest(
            messages=[ChatMessage(role="user", content="What is the password requirement?")],
            model="gpt-4o-mini",
            use_rag=True
        )

        response = await chat_service.generate_response(mock_db, request)
        assert response.sources is not None
        assert len(response.sources) > 0
        assert response.sources[0].title == "Global_Compliance_2026.md"
