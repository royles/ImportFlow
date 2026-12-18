"""SQL dialects ImportFlow parses: DuckDB for its own queries, Impala and Hive for warehouse DDL."""

import re

# Every DuckDB connection that runs a user's SQL: no files, URLs or extensions, and no SET to undo it.
# A connection may first be given `allowed_directories` (the dataset files it needs) before it is locked.
DUCKDB_LOCKED = {
    "enable_external_access": False,
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
    "lock_configuration": True,
}

DIALECTS = {
    "duckdb": {"label": "DuckDB", "sqlglot": "duckdb", "quote": '"'},
    "impala": {"label": "Impala", "sqlglot": "hive", "quote": "`"},
    "hive": {"label": "Hive", "sqlglot": "hive", "quote": "`"},
}


def get(dialect: str) -> dict:
    return DIALECTS.get(dialect, DIALECTS["duckdb"])


def quote(identifier: str, dialect: str = "duckdb") -> str:
    mark = get(dialect)["quote"]
    return f"{mark}{identifier.replace(mark, mark * 2)}{mark}"


_SAFE = re.compile(r"^[A-Za-z0-9_\-\.\$ ]+$")


def safe_identifier(value: str) -> bool:
    """Names read from a warehouse are quoted anyway; this rejects anything that is not a plain name."""
    return bool(value) and bool(_SAFE.match(value)) and len(value) <= 200
