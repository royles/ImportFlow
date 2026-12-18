"""Other unstructured content, kept as raw objects with what can be read cheaply.

Text, Markdown and email get the same text insight as PDFs. Word documents get
their text and core properties. Images and audio get their dimensions or basic
properties from the file header only; deeper analysis (EXIF, transcription) is
left for a later release.
"""

import email
import email.policy
import re
import struct
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from backend import textmeta
from backend.formats import UNSTRUCTURED, Handler
from backend.formats.textutil import control_ratio, decode_head

MAX_TEXT_BYTES = 64 * 1024 * 1024


def _read_text(path: Path) -> str:
    with open(path, "rb") as handle:
        data = handle.read(MAX_TEXT_BYTES)
    decoded = decode_head(data[:65536])
    encoding = decoded[1] if decoded else "utf-8"
    return data.decode(encoding if encoding != "utf-8" else "utf-8-sig", errors="replace")


def _text_result(text: str, properties: dict) -> dict:
    return {"status": "complete", "properties": properties, "needs_ocr": False, "pages": [{"page": 1, "text": text, "characters": len(text)}],
            "text": text, "insight": textmeta.analyse(text), "notes": []}


class Text(Handler):
    name = "text"
    label = "Plain text or Markdown"
    kind = UNSTRUCTURED
    extensions = (".txt", ".md", ".markdown", ".rst", ".log")
    content_type = "text/plain"

    def sniff(self, head: bytes, extension: str) -> float:
        decoded = decode_head(head)
        if decoded is None or control_ratio(decoded[0]) > 0.01:
            return 0.0
        return 0.7 if extension in self.extensions else 0.2

    def extract(self, path: Path, options: dict) -> dict:
        text = _read_text(path)
        title = next((line.lstrip("# ").strip() for line in text.splitlines() if line.strip()), "")[:200]
        return _text_result(text, {"title": title, "lines": text.count("\n") + 1})


class Email(Handler):
    name = "email"
    label = "Email message (.eml)"
    kind = UNSTRUCTURED
    extensions = (".eml",)
    content_type = "message/rfc822"

    def sniff(self, head: bytes, extension: str) -> float:
        decoded = decode_head(head)
        if decoded is None:
            return 0.0
        text = decoded[0][:4000]
        headers = sum(1 for name in ("From:", "To:", "Subject:", "Date:", "Message-ID:", "MIME-Version:") if re.search(rf"^{name}", text, re.M | re.I))
        return 0.9 if headers >= 3 else (0.5 if extension == ".eml" and headers else 0.0)

    def extract(self, path: Path, options: dict) -> dict:
        with open(path, "rb") as handle:
            message = email.message_from_binary_file(handle, policy=email.policy.default)
        body = message.get_body(preferencelist=("plain", "html"))
        text = body.get_content() if body is not None else ""
        if body is not None and body.get_content_type() == "text/html":
            text = re.sub(r"<[^>]+>", " ", text)
        attachments = [part.get_filename() or "" for part in message.iter_attachments()]
        return _text_result(text, {
            "title": str(message.get("Subject", "")), "from": str(message.get("From", "")), "to": str(message.get("To", "")),
            "date": str(message.get("Date", "")), "attachments": attachments,
        })


class Word(Handler):
    name = "docx"
    label = "Word document (.docx)"
    kind = UNSTRUCTURED
    extensions = (".docx",)
    content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    def sniff(self, head: bytes, extension: str) -> float:
        if head.startswith(b"PK\x03\x04") and b"word/" in head[:65536]:
            return 0.95
        return 0.5 if head.startswith(b"PK\x03\x04") and extension == ".docx" else 0.0

    def extract(self, path: Path, options: dict) -> dict:
        from backend.formats.spreadsheet import check_zip

        archive = check_zip(path)
        w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        try:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
            paragraphs = ["".join(node.text or "" for node in p.iter(f"{w}t")) for p in root.iter(f"{w}p")]
            props = {}
            if "docProps/core.xml" in archive.namelist():
                core = ElementTree.fromstring(archive.read("docProps/core.xml"))
                for node in core:
                    props[node.tag.split("}")[-1]] = (node.text or "").strip()
        except (KeyError, ElementTree.ParseError, zipfile.BadZipFile):
            return {"status": "failed", "error": "The Word document could not be read.", "needs_ocr": False}
        finally:
            archive.close()
        text = "\n".join(paragraphs)
        return _text_result(text, {"title": props.get("title", ""), "author": props.get("creator", ""), "created": props.get("created", ""),
                                   "modified": props.get("modified", ""), "paragraphs": len(paragraphs)})


class Image(Handler):
    name = "image"
    label = "Image (PNG, JPEG, GIF, TIFF)"
    kind = UNSTRUCTURED
    extensions = (".png", ".jpg", ".jpeg", ".gif", ".tif", ".tiff", ".webp")
    content_type = "image/*"
    _MAGIC = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF8": "image/gif", b"II*\x00": "image/tiff", b"MM\x00*": "image/tiff"}

    def sniff(self, head: bytes, extension: str) -> float:
        if any(head.startswith(magic) for magic in self._MAGIC) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
            return 0.97
        return 0.0

    def extract(self, path: Path, options: dict) -> dict:
        with open(path, "rb") as handle:
            head = handle.read(65536)
        width = height = None
        if head.startswith(b"\x89PNG"):
            width, height = struct.unpack(">II", head[16:24])
        elif head.startswith(b"GIF8"):
            width, height = struct.unpack("<HH", head[6:10])
        elif head.startswith(b"\xff\xd8"):
            index = 2
            while index + 9 < len(head):
                if head[index] != 0xFF:
                    break
                marker, size = head[index + 1], struct.unpack(">H", head[index + 2:index + 4])[0]
                if marker in (0xC0, 0xC1, 0xC2):
                    height, width = struct.unpack(">HH", head[index + 5:index + 9])
                    break
                index += 2 + size
        properties = {"width": width, "height": height, "has_exif": b"Exif\x00\x00" in head}
        return {"status": "partial", "properties": properties, "needs_ocr": True, "pages": [], "text": "",
                "insight": {}, "notes": ["Images are stored as they are; text in them needs OCR, which is not part of this release."]}


class Audio(Handler):
    name = "audio"
    label = "Audio (MP3, WAV, FLAC, OGG)"
    kind = UNSTRUCTURED
    extensions = (".mp3", ".wav", ".flac", ".ogg", ".m4a")
    content_type = "audio/*"

    def sniff(self, head: bytes, extension: str) -> float:
        if head.startswith((b"ID3", b"fLaC", b"OggS")) or (head[:4] == b"RIFF" and head[8:12] == b"WAVE") or head[:2] == b"\xff\xfb":
            return 0.95
        return 0.0

    def extract(self, path: Path, options: dict) -> dict:
        properties = {}
        with open(path, "rb") as handle:
            head = handle.read(64)
        if head[:4] == b"RIFF" and head[8:12] == b"WAVE" and head[12:16] == b"fmt ":
            channels, rate = struct.unpack("<HI", head[22:28])
            properties = {"channels": channels, "sample_rate": rate}
        return {"status": "partial", "properties": properties, "needs_ocr": False, "pages": [], "text": "", "insight": {},
                "notes": ["Audio is stored as it is; transcription is not part of this release."]}
