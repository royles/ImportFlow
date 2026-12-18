"""Group warehouse column types (Trino, Impala, DuckDB, Postgres spellings) into a few kinds."""

import re

_BOOLEAN = re.compile(r"^bool", re.I)
_TEMPORAL = re.compile(r"(date|time|interval)", re.I)
_NUMERIC = re.compile(r"(int|decimal|numeric|double|float|real|number|money|hugeint)", re.I)
_TEXT = re.compile(r"(char|string|text|uuid|varchar|enum|json)", re.I)


def kind_of(type_name: str) -> str:
    """numeric, temporal, boolean, text or other."""
    text = str(type_name or "").strip()
    if _BOOLEAN.search(text):
        return "boolean"
    if _TEMPORAL.search(text):
        return "temporal"
    if _NUMERIC.search(text):
        return "numeric"
    if _TEXT.search(text):
        return "text"
    return "other"


def compatible(a: str, b: str) -> bool:
    """Whether two columns can sensibly be compared or joined. Unknown kinds are given the benefit of the doubt."""
    return "other" in (a, b) or a == b
