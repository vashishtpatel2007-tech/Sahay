"""Local PDF/image extraction for staff review. Original files stay intact."""

from __future__ import annotations

import io
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
MAX_PAGES = 40
MAX_OCR_PAGES = 3


def document_type(content: bytes) -> str:
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    raise ValueError("Upload a PDF, PNG, or JPEG.")


def _ocr(path: Path) -> str:
    if not shutil.which("tesseract"):
        return ""
    try:
        proc = subprocess.run(["tesseract", str(path), "stdout"], capture_output=True,
                              timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.decode("utf-8", errors="replace")[:4000]


def extract_document(content: bytes, mime_type: str, *, hospital_data: bool = False) -> dict:
    pages: list[tuple[int, str]] = []
    if mime_type == "application/pdf":
        from pypdf import PdfReader
        try:
            pdf = PdfReader(io.BytesIO(content))
            if pdf.is_encrypted or not 1 <= len(pdf.pages) <= MAX_PAGES:
                raise ValueError("Use an unlocked PDF with 1 to 40 pages.")
            for index, page in enumerate(pdf.pages, start=1):
                # Avoid attempting to expand unusually large compressed page streams.
                stream = page.get("/Contents")
                streams = stream.get_object() if stream is not None else []
                streams = streams if isinstance(streams, list) else [streams]
                if sum(len(getattr(item.get_object(), "_data", b"")) for item in streams) > 1_500_000:
                    continue
                text = (page.extract_text() or "").strip()[:4000]
                if text:
                    pages.append((index, text))
                if not hospital_data and sum(len(text) for _, text in pages) >= 12000:
                    break
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("The PDF could not be read.") from exc
        if not pages and shutil.which("pdftoppm") and shutil.which("tesseract"):
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                source = root / "source.pdf"
                source.write_bytes(content)
                try:
                    subprocess.run(["pdftoppm", "-f", "1", "-l", str(MAX_OCR_PAGES), "-r", "150",
                                    "-png", str(source), str(root / "page")],
                                   capture_output=True, check=True, timeout=12)
                except (OSError, subprocess.SubprocessError):
                    pass
                for index, path in enumerate(sorted(root.glob("page-*.png")), start=1):
                    text = _ocr(path)
                    if text:
                        pages.append((index, text))
    else:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / ("source.png" if mime_type == "image/png" else "source.jpg")
            source.write_bytes(content)
            text = _ocr(source)
            if text:
                pages.append((1, text))
    if hospital_data:
        text = "\n\n".join(value for _, value in pages)
        if len(text) > 100000:
            raise ValueError("Split this document into smaller sections before uploading.")
        return {"text": text}
    fields = []
    patterns = {
        "Report reference": r"^\s*(?:report\s*(?:no\.?|number|id)|accession\s*(?:no\.?|id))\s*[:#-]\s*(\S.{0,48})",
        "Report date": r"^\s*(?:report date|issued on|collection date)\s*[:#-]\s*(\S.{0,50})",
        "Report type": r"^\s*(?:test name|report type|investigation)\s*[:#-]\s*(\S.{0,75})",
    }
    for label, pattern in patterns.items():
        for index, page_text in pages:
            if match := re.search(pattern, page_text, re.I | re.M):
                fields.append({"label": label, "value": match[1].strip(), "page": index})
                break
    return {
        "candidates": fields,
        "pages": [{"page": index, "excerpt": value[:900]} for index, value in pages[:8]],
        "status": "ready_for_review" if pages else "manual_review",
    }

def extract_hospital_data(content: bytes, filename: str) -> tuple[str, str]:
    extension = Path(filename).suffix.lower()
    if extension in {".txt", ".md", ".csv"}:
        if b"\x00" in content:
            raise ValueError("Use a UTF-8 text, Markdown, or CSV file.")
        try:
            text = content.decode("utf-8-sig").strip()
        except UnicodeError as exc:
            raise ValueError("Save the file as UTF-8 and try again.") from exc
        if len(text) > 100000:
            raise ValueError("Split this document into smaller sections before uploading.")
        return "text/plain", text
    mime_type = document_type(content)
    return mime_type, extract_document(content, mime_type, hospital_data=True)["text"]
