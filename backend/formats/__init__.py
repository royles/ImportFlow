"""Pluggable readers for uploaded files.

Each handler says how sure it is that some bytes are its format (`sniff`), whether
the format is structured (rows and columns, loaded into the warehouse) or
unstructured (kept as a raw object, with metadata extracted), and reads it.

Add a format by writing a `Handler` subclass and listing it in `HANDLERS`.
"""

from dataclasses import dataclass, field
from pathlib import Path

import pyarrow as pa

STRUCTURED, UNSTRUCTURED = "structured", "unstructured"


@dataclass
class Sheet:
    """One table read from a file: a CSV, one worksheet, or a JSON array."""

    name: str
    table: pa.Table  # every column as text, or already typed when `typed`
    header: list[str]
    header_row: int = 0  # 0-based row of the header in the source, -1 when there is none
    header_confidence: float = 1.0
    typed: bool = False
    total_rows: int = 0
    truncated: bool = False
    notes: list[str] = field(default_factory=list)


class Handler:
    name = ""
    label = ""
    kind = STRUCTURED
    extensions: tuple[str, ...] = ()
    content_type = "application/octet-stream"

    def sniff(self, head: bytes, extension: str) -> float:
        """0 (not this format) to 1 (certainly this format), from the first bytes and the file name's extension."""
        return 0.0

    def read(self, path: Path, options: dict) -> list[Sheet]:
        raise NotImplementedError

    def extract(self, path: Path, options: dict) -> dict:
        raise NotImplementedError


def handlers() -> list[Handler]:
    from backend.formats.delimited import Delimited
    from backend.formats.jsonish import JsonLines, JsonDocument
    from backend.formats.parquet import Parquet
    from backend.formats.pdf import Pdf
    from backend.formats.raw import Email, Image, Audio, Text, Word
    from backend.formats.spreadsheet import Ods, Xls, Xlsx

    return [Pdf(), Xlsx(), Xls(), Ods(), Parquet(), JsonLines(), JsonDocument(), Delimited(), Email(), Word(), Image(), Audio(), Text()]


def get(name: str) -> Handler:
    for handler in handlers():
        if handler.name == name:
            return handler
    raise KeyError(name)


def supported_extensions() -> list[str]:
    return sorted({ext for handler in handlers() for ext in handler.extensions})
