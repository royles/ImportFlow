"""Shared helpers for reading text and building string tables."""

import pyarrow as pa

_ENCODINGS = ("utf-8-sig", "utf-16", "cp1252", "latin-1")


def decode_head(head: bytes) -> tuple[str, str] | None:
    """(text, encoding) when `head` looks like text, else None. A NUL byte outside UTF-16 means binary."""
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return head.decode("utf-16", errors="ignore"), "utf-16"
        except UnicodeDecodeError:
            return None
    if b"\x00" in head:
        return None
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            # The head may end mid-character; ignore a broken tail only.
            text = head.decode(encoding) if encoding != "utf-8-sig" else head.decode(encoding, errors="strict")
            return text, ("utf-8" if encoding == "utf-8-sig" else encoding)
        except UnicodeDecodeError as exc:
            if encoding == "utf-8-sig" and exc.start > len(head) - 4:
                return head[: exc.start].decode(encoding), "utf-8"
            continue
    return None


def control_ratio(text: str) -> float:
    if not text:
        return 0.0
    bad = sum(1 for ch in text if ord(ch) < 32 and ch not in "\t\r\n\f")
    return bad / len(text)


def string_table(rows: list[list], width: int) -> pa.Table:
    """A table of `width` text columns named c0..cN from ragged rows; missing cells are null."""
    columns = [[] for _ in range(width)]
    for row in rows:
        for index in range(width):
            value = row[index] if index < len(row) else None
            columns[index].append(None if value is None else str(value))
    return pa.table({f"c{index}": pa.array(values, type=pa.string()) for index, values in enumerate(columns)})


def cell_text(value) -> str | None:
    """A spreadsheet cell as text: dates as ISO 8601, whole floats without .0, booleans as true/false."""
    import datetime as dt

    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dt.datetime):
        return value.isoformat(sep=" ") if (value.hour, value.minute, value.second, value.microsecond) != (0, 0, 0, 0) else value.date().isoformat()
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)
    text = str(value)
    return text if text.strip() else None
