"""Paths, limits and environment for a Cloudera AI project.

Every setting is an `IMPORTFLOW_*` environment variable, so an operator sets it on the
CAI application. Nothing here is a secret.
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "IMPORTFLOW_"


def env(name: str, default: str = "") -> str:
    return os.environ.get(PREFIX + name, default).strip()


def env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(int(env(name, str(default)) or default), high))
    except ValueError:
        return default


def env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        return max(low, min(float(env(name, str(default)) or default), high))
    except ValueError:
        return default


def env_flag(name: str, default: bool = False) -> bool:
    value = env(name).lower()
    if not value:
        return default
    return value in ("1", "yes", "true", "on")


def data_dir() -> Path:
    """Root of everything ImportFlow writes: the catalog, the local warehouse and lakehouse, and upload staging."""
    raw = env("DATA_DIR", "data") or "data"
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT / path
    path.mkdir(parents=True, exist_ok=True)
    return path


def sub_dir(name: str) -> Path:
    path = data_dir() / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def staging_dir() -> Path:
    """Chunks of uploads in progress. Names inside are server-made ids, never the client's file name."""
    return sub_dir("staging")


def max_upload_bytes() -> int:
    """Largest file one upload may carry. Default 2 GB."""
    return env_int("MAX_UPLOAD_MB", 2048, 1, 1024 * 1024) * 1024 * 1024


def chunk_bytes() -> int:
    """Size of each chunk the browser sends. The server accepts chunks up to this size plus a little slack."""
    return env_int("CHUNK_MB", 8, 1, 64) * 1024 * 1024


def sample_rows() -> int:
    """Rows from the top of a table file that are examined (and sent to a model, when one is set) to find where the table starts."""
    return env_int("SAMPLE_ROWS", 10, 3, 50)


def max_rows_per_table() -> int:
    """Most rows read from one sheet or file. 0 is not allowed, so a runaway file cannot fill the disk."""
    return env_int("MAX_ROWS", 5_000_000, 1000, 500_000_000)


def max_columns() -> int:
    return env_int("MAX_COLUMNS", 1000, 10, 10_000)


def query_max_rows() -> int:
    return env_int("QUERY_MAX_ROWS", 5000, 10, 1_000_000)


def query_timeout() -> int:
    return env_int("QUERY_TIMEOUT", 60, 1, 3600)


def staging_hours() -> int:
    """Uploads not committed within this many hours are deleted."""
    return env_int("STAGING_HOURS", 24, 1, 24 * 30)


def link_review_below() -> float:
    """Links and merges scored below this are not suggested at all."""
    return env_float("LINK_MIN_CONFIDENCE", 0.35, 0.0, 1.0)


def link_confident_at() -> float:
    """Links scored at or above this are recorded as suggested without asking. Between the two, the user is asked."""
    return env_float("LINK_CONFIDENT", 0.8, 0.0, 1.0)


def auto_apply_at() -> float:
    """Merge actions scored at or above this are applied without review, when auto-apply is on. 0 turns it off."""
    return env_float("AUTO_APPLY_CONFIDENCE", 0.0, 0.0, 1.0)

