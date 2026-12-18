"""Header detection, column names and type inference for text columns.

Types are inferred from a sample of each column and applied in DuckDB, so a
column whose values do not all fit is reported (how many values failed) rather
than silently dropped. The user can change any type before the data is stored.
"""

import re
from collections import Counter

from backend import dialects

TYPES = ("BIGINT", "DOUBLE", "DECIMAL(38,6)", "BOOLEAN", "DATE", "TIMESTAMP", "VARCHAR")

_NULLS = {"", "na", "n/a", "nan", "null", "none", "nil", "-", "--", "#n/a"}
_INT = re.compile(r"^[+-]?\d{1,18}$")
_GROUPED = re.compile(r"^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$")
_FLOAT = re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?$")
_CURRENCY = re.compile(r"^[+-]?\s*[£$€¥]\s*[\d,]*\.?\d+$")
_PERCENT = re.compile(r"^[+-]?\d+(\.\d+)?\s*%$")
_BOOL = {"true", "false", "yes", "no", "y", "n", "t", "f"}
_DATE_PATTERNS = [
    (re.compile(r"^\d{4}-\d{2}-\d{2}$"), "%Y-%m-%d"),
    (re.compile(r"^\d{4}/\d{2}/\d{2}$"), "%Y/%m/%d"),
    (re.compile(r"^\d{1,2}/\d{1,2}/\d{4}$"), "%d/%m/%Y"),
    (re.compile(r"^\d{1,2}-\d{1,2}-\d{4}$"), "%d-%m-%Y"),
    (re.compile(r"^\d{1,2}\.\d{1,2}\.\d{4}$"), "%d.%m.%Y"),
    (re.compile(r"^\d{1,2} [A-Za-z]{3} \d{4}$"), "%d %b %Y"),
    (re.compile(r"^\d{1,2}-[A-Za-z]{3}-\d{4}$"), "%d-%b-%Y"),
]
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")


def is_null(value) -> bool:
    return value is None or str(value).strip().lower() in _NULLS


def kind_of(text: str) -> str:
    value = text.strip()
    lower = value.lower()
    if _INT.match(value):
        return "integer"
    if _FLOAT.match(value) or _GROUPED.match(value) or _CURRENCY.match(value) or _PERCENT.match(value):
        return "decimal"
    if lower in _BOOL:
        return "boolean"
    if _STAMP.match(value):
        return "timestamp"
    if any(pattern.match(value) for pattern, _ in _DATE_PATTERNS):
        return "date"
    return "text"


def _date_format(values: list[str]) -> str:
    """The date format that fits the most values. Day-first and month-first are told apart by values over 12."""
    counts = Counter()
    for value in values:
        for pattern, fmt in _DATE_PATTERNS:
            if pattern.match(value.strip()):
                counts[fmt] += 1
                break
    if not counts:
        return "%Y-%m-%d"
    fmt = counts.most_common(1)[0][0]
    if fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y"):
        sep = fmt[2]
        firsts = [int(v.strip().split(sep)[0]) for v in values if v.strip().count(sep) == 2 and v.strip().split(sep)[0].isdigit()]
        seconds = [int(v.strip().split(sep)[1]) for v in values if v.strip().count(sep) == 2 and v.strip().split(sep)[1].isdigit()]
        if seconds and max(seconds) > 12 and (not firsts or max(firsts) <= 12):
            fmt = f"%m{sep}%d{sep}%Y"
    return fmt


def infer_column(values: list) -> dict:
    """{type, format, confidence, nulls, mismatches, examples} from a sample of text values."""
    present = [str(v).strip() for v in values if not is_null(v)]
    nulls = len(values) - len(present)
    if not present:
        return {"type": "VARCHAR", "format": "", "confidence": 0.5, "nulls": nulls, "mismatches": 0, "examples": []}
    kinds = Counter(kind_of(value) for value in present)
    total = len(present)
    examples = list(dict.fromkeys(present))[:5]

    def share(*names) -> float:
        return sum(kinds[name] for name in names) / total

    if share("integer") >= 0.98 and not any(len(v.lstrip("+-")) > 1 and v.lstrip("+-").startswith("0") for v in present[:200]):
        chosen, fmt = "BIGINT", ""
        fit = share("integer")
    elif share("integer", "decimal") >= 0.98:
        fit = share("integer", "decimal")
        money = any(_CURRENCY.match(v) for v in present[:500])
        percent = any(_PERCENT.match(v) for v in present[:500])
        chosen, fmt = ("DECIMAL(38,6)" if money else "DOUBLE"), ("currency" if money else "percent" if percent else "")
    elif share("boolean") >= 0.98 and len({v.lower() for v in present}) <= 2:
        chosen, fmt, fit = "BOOLEAN", "", share("boolean")
    elif share("timestamp") >= 0.95:
        chosen, fmt, fit = "TIMESTAMP", "", share("timestamp")
    elif share("date", "timestamp") >= 0.95 and kinds["date"]:
        chosen, fmt, fit = "DATE", _date_format(present[:2000]), share("date", "timestamp")
    else:
        chosen, fmt, fit = "VARCHAR", "", 1.0
    mismatches = int(round((1 - fit) * total)) if chosen != "VARCHAR" else 0
    confidence = round(min(1.0, fit * (0.6 + 0.4 * min(total, 50) / 50)), 3)
    return {"type": chosen, "format": fmt, "confidence": confidence, "nulls": nulls, "mismatches": mismatches, "examples": examples}


def detect_header(rows: list[list]) -> tuple[int, float]:
    """(0-based index of the header row or -1, confidence). Leading title or blank rows above a table are skipped."""
    sample = [[None if is_null(c) else str(c).strip() for c in row] for row in rows[:60]]
    sample = [row for row in sample]
    if not sample:
        return -1, 0.5
    width = max((sum(1 for c in row if c is not None) for row in sample), default=0)
    if width == 0:
        return -1, 0.5
    start = 0
    for index, row in enumerate(sample[:20]):
        filled = sum(1 for c in row if c is not None)
        if filled >= max(1, (width + 1) // 2):
            start = index
            break
    candidate = sample[start]
    body = sample[start + 1:]
    filled = [c for c in candidate if c is not None]
    if not filled:
        return -1, 0.5
    if any(kind_of(c) in ("integer", "decimal", "date", "timestamp") for c in filled):
        return (-1, 0.85) if start == 0 else (start - 1, 0.4)
    unique = len(set(c.lower() for c in filled)) == len(filled)
    typed_body_columns = 0
    for index in range(len(candidate)):
        column = [row[index] for row in body if index < len(row) and row[index] is not None]
        if column and sum(1 for c in column if kind_of(c) != "text") / len(column) > 0.6:
            typed_body_columns += 1
    if typed_body_columns and unique:
        return start, 0.95
    if unique and body:
        repeats = sum(1 for index, c in enumerate(candidate) if c is not None and any(index < len(r) and r[index] == c for r in body))
        return (start, 0.7) if repeats == 0 else (start, 0.5)
    return start, 0.55


_NAME = re.compile(r"[^0-9a-zA-Z]+")


def column_names(header: list, width: int) -> list[str]:
    """Safe, unique, lower-case column names from header labels; blanks become column_N."""
    names, seen = [], set()
    for index in range(width):
        label = header[index] if index < len(header) else None
        base = _NAME.sub("_", str(label or "").strip()).strip("_").lower()[:60] or f"column_{index + 1}"
        if base[0].isdigit():
            base = "c_" + base
        name, n = base, 2
        while name in seen:
            name, n = f"{base}_{n}", n + 1
        seen.add(name)
        names.append(name)
    return names


def cast_sql(column: str, type_name: str, fmt: str = "") -> str:
    """A DuckDB expression turning text column `column` into `type_name`; unreadable values become NULL."""
    ident = dialects.quote(column)
    nulls = ", ".join(f"'{item}'" for item in sorted(_NULLS))
    text = f"CASE WHEN lower(trim({ident})) IN ({nulls}) THEN NULL ELSE trim({ident}) END"
    if type_name == "VARCHAR":
        return text
    if type_name == "BIGINT":
        return f"TRY_CAST(replace({text}, ',', '') AS BIGINT)"
    if type_name in ("DOUBLE", "DECIMAL(38,6)"):
        cleaned = f"regexp_replace({text}, '[£$€¥,%\\s]', '', 'g')"
        value = f"TRY_CAST({cleaned} AS {type_name})"
        return f"({value} / 100)" if fmt == "percent" else value
    if type_name == "BOOLEAN":
        return (
            f"CASE WHEN lower({text}) IN ('true','yes','y','t','1') THEN TRUE "
            f"WHEN lower({text}) IN ('false','no','n','f','0') THEN FALSE ELSE NULL END"
        )
    if type_name == "DATE":
        fmt = fmt or "%Y-%m-%d"
        return f"COALESCE(TRY_CAST(TRY_STRPTIME({text}, '{fmt}') AS DATE), TRY_CAST({text} AS DATE))"
    if type_name == "TIMESTAMP":
        return f"TRY_CAST({text} AS TIMESTAMP)"
    raise ValueError(type_name)
