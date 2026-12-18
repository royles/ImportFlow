"""PDF documents: kept as raw objects, with properties, text per page and insight extracted.

Pages with images but almost no text are scanned. When no OCR engine is installed
(pytesseract and the tesseract binary), the document is flagged `needs_ocr` rather
than failing; its properties and any text that does exist are still extracted.
"""

import datetime as dt
import re
import shutil
from pathlib import Path

from backend import textmeta
from backend.errors import BadRequest
from backend.formats import UNSTRUCTURED, Handler

MIN_TEXT_PER_PAGE = 25
MAX_PAGES = 5000


def ocr_available() -> bool:
    try:
        import pytesseract  # noqa: F401
    except ImportError:
        return False
    return shutil.which("tesseract") is not None


def _date(value) -> str:
    if isinstance(value, dt.datetime):
        return value.isoformat()
    text = str(value or "")
    if text.startswith("D:"):
        digits = re.sub(r"\D", "", text[2:16])
        for fmt, size in (("%Y%m%d%H%M%S", 14), ("%Y%m%d%H%M", 12), ("%Y%m%d", 8), ("%Y", 4)):
            if len(digits) >= size:
                try:
                    return dt.datetime.strptime(digits[:size], fmt).isoformat()
                except ValueError:
                    continue
    return text


def _has_images(page) -> bool:
    try:
        resources = page.get("/Resources") or {}
        objects = resources.get("/XObject") or {}
        return any((objects[key].get_object() or {}).get("/Subtype") == "/Image" for key in objects)
    except Exception:
        return False


class Pdf(Handler):
    name = "pdf"
    label = "PDF document"
    kind = UNSTRUCTURED
    extensions = (".pdf",)
    content_type = "application/pdf"

    def sniff(self, head: bytes, extension: str) -> float:
        return 0.99 if head[:1024].lstrip().startswith(b"%PDF-") else 0.0

    def extract(self, path: Path, options: dict) -> dict:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError

        try:
            reader = PdfReader(str(path))
            if reader.is_encrypted and not reader.decrypt(""):
                return {"status": "failed", "error": "The PDF is password protected, so its text could not be read.", "encrypted": True}
        except (PdfReadError, ValueError, OSError) as exc:
            raise BadRequest(f"The PDF could not be read: {str(exc)[:200]}") from exc
        info = {}
        try:
            info = reader.metadata or {}
        except Exception:
            pass
        pages, scanned = [], []
        count = len(reader.pages)
        for number, page in enumerate(reader.pages[:MAX_PAGES], 1):
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""
            pages.append({"page": number, "text": text, "characters": len(text.strip())})
            if len(text.strip()) < MIN_TEXT_PER_PAGE and _has_images(page):
                scanned.append(number)
        full = "\n\n".join(p["text"] for p in pages)
        needs_ocr = bool(scanned) and len(scanned) >= max(1, count // 2) and not ocr_available()
        notes = []
        if scanned:
            notes.append(
                f"{len(scanned)} of {count} pages look scanned (images without text)."
                + (" No OCR engine is installed, so they are flagged as needing OCR." if not ocr_available() else "")
            )
        insight = textmeta.analyse(full) if full.strip() else {"language": "", "entities": {}, "keywords": [], "summary": "", "tables": [], "characters": 0, "words": 0}
        return {
            "status": "partial" if needs_ocr else "complete",
            "properties": {
                "page_count": count,
                "title": str(info.get("/Title") or "").strip(),
                "author": str(info.get("/Author") or "").strip(),
                "subject": str(info.get("/Subject") or "").strip(),
                "creator": str(info.get("/Creator") or "").strip(),
                "producer": str(info.get("/Producer") or "").strip(),
                "created": _date(info.get("/CreationDate")),
                "modified": _date(info.get("/ModDate")),
                "pdf_version": getattr(reader, "pdf_header", "").replace("%PDF-", ""),
            },
            "needs_ocr": needs_ocr,
            "scanned_pages": scanned,
            "pages": pages,
            "text": full,
            "insight": insight,
            "notes": notes,
        }
