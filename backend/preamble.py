"""Rules for the top of a table file: where the table starts, and what the lines above it say.

Exports often put a few lines of description above the table: where the data came from, when
it was last updated, who owns it. This finds the first row of the table among the first rows of
the file, and reads each line above it as a metadata entry (`Last updated: 2026-11-30`,
`Source,Acme CRM`, or a bare title). It also checks a table start that a model proposes.
"""

import datetime as dt
import re
from collections import Counter

from backend import infer

ROLES = ("source", "title", "last_updated", "owner", "period", "description", "units", "other")

_ROLE_KEYS = [
    ("source", r"(data )?source|system|origin|extracted from|exported from|export from|provider|database|dataset source"),
    ("last_updated", r"last (updated?|modified|refreshed|run)|updated( on| at)?|as (of|at)|refreshed|generated( on| at)?|extract(ed)? (date|on)|export(ed)? (date|on)|run date|report date|date"),
    ("title", r"title|report( name)?|name|dataset( name)?|table"),
    ("owner", r"owner|author|created by|prepared by|contact|steward|maintainer|department|team"),
    ("period", r"period|date range|reporting period|range|fiscal (year|period)|from|to|year|quarter"),
    ("description", r"description|notes?|comments?|about|purpose"),
    ("units", r"units?|currency|measure"),
]
_SOURCE_LINE = re.compile(r"^(exported|extracted|downloaded|generated|taken|pulled)\s+(from|by)\b|\b(export|extract|dump|feed)\s+(from|of)\b", re.I)
_KEY_VALUE = re.compile(r"^\s*([^:=]{1,60}?)\s*[:=]\s*(.+?)\s*$")


def _cells(row) -> list[str | None]:
    return [None if infer.is_null(c) else str(c).strip() for c in row]


def width(row) -> int:
    """Position of the last non-empty cell, so trailing empty fields do not count."""
    cells = _cells(row)
    for index in range(len(cells) - 1, -1, -1):
        if cells[index] is not None:
            return index + 1
    return 0


def filled(row) -> int:
    return sum(1 for c in _cells(row) if c is not None)


def _table_width(rows: list[list]) -> int:
    counts = Counter(w for w in (width(r) for r in rows) if w >= 2)
    if not counts:
        return 0
    top = max(counts.values())
    return max(w for w, n in counts.items() if n == top)


def _looks_like_table(rows: list[list], index: int, table_width: int) -> bool:
    """Whether the rows from `index` on look like one table of `table_width` columns."""
    row = rows[index]
    if filled(row) < max(2, -(-table_width * 3 // 4)):
        return False
    following = [r for r in rows[index + 1:index + 7] if filled(r) > 0]
    if not following:
        return True
    fitting = sum(1 for r in following if filled(r) >= max(1, table_width // 2) and width(r) <= table_width + 1)
    return fitting / len(following) >= 0.6


def find_table_start(rows: list[list], limit: int) -> tuple[int, float]:
    """(0-based row where the table starts, confidence). Row 0 unless the rows above it look like metadata.

    Only the first `limit` rows are considered for the start: the data may begin on row 0, and a
    table that starts later than that must be pointed out by hand.
    """
    sample = rows[:60]
    table_width = _table_width(sample)
    if table_width < 2:
        return 0, 0.6
    for index in range(min(limit + 1, len(sample))):
        if filled(sample[index]) and _looks_like_table(sample, index, table_width):
            return index, (0.9 if index == 0 else 0.8)
    return 0, 0.4


def _role(key: str) -> str:
    normal = re.sub(r"[^a-z ]+", " ", key.lower()).strip()
    normal = re.sub(r"\s+", " ", normal)
    for role, pattern in _ROLE_KEYS:
        if re.fullmatch(pattern, normal):
            return role
    for role, pattern in _ROLE_KEYS:
        if role != "title" and re.search(rf"\b({pattern})\b", normal):
            return role
    return "other"


def _iso(value: str) -> str:
    """The value as an ISO date or timestamp when it is one, else ''."""
    text = value.strip()
    kind = infer.kind_of(text)
    if kind == "timestamp":
        return text.replace("T", " ")[:19]
    if kind == "date":
        fmt = infer._date_format([text])
        try:
            return dt.datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            return ""
    return ""


def read_lines(rows: list[list], end: int) -> list[dict]:
    """One entry per non-empty row above row `end`: {row, text, key, value, role, iso}."""
    entries, seen_title = [], False
    for index, row in enumerate(rows[:end]):
        cells = [c for c in _cells(row) if c is not None]
        if not cells:
            continue
        text = ", ".join(cells)
        key = value = ""
        if len(cells) >= 2:
            key, value = cells[0], ", ".join(cells[1:])
        else:
            found = _KEY_VALUE.match(cells[0])
            if found:
                key, value = found.group(1), found.group(2)
        key = key.rstrip(":= ").strip()
        if key and (len(key) > 60 or infer.kind_of(key) != "text"):
            key, value = "", ""
        if key:
            role = _role(key)
        elif infer.kind_of(text) in ("date", "timestamp"):
            role, value = "last_updated", text
        elif _SOURCE_LINE.search(text) and len(text) <= 120:
            role, value = "source", text
        elif not seen_title and len(text) <= 120:
            role, value = "title", text
        else:
            role, value = "other", text
        if role == "title":
            seen_title = True
        entries.append({"row": index, "text": text[:300], "key": key[:60], "value": value[:300], "role": role,
                        "iso": _iso(value) if role in ("last_updated", "period") else ""})
    return entries


def properties(entries: list[dict]) -> dict:
    """The first value found for each role, with a date written as ISO 8601 where one was read."""
    out = {}
    for entry in entries:
        role = entry["role"]
        if role != "other" and role not in out and entry["value"]:
            out[role] = entry["iso"] or entry["value"]
    return out
