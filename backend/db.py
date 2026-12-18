"""The ImportFlow catalog: one SQLite file, `catalog.db`, in the data directory.

It records what was uploaded and where it went, never the data itself. Structured
data lives in Iceberg tables and unstructured content in an object store; both are
reached through the connections listed here.
"""

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from backend.settings import data_dir

_lock = threading.Lock()
_ready: set[str] = set()

SCHEMA = """
CREATE TABLE IF NOT EXISTS connections (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL,              -- lakehouse or warehouse
    type TEXT NOT NULL,              -- local, s3, adls, gcs / impala, hive
    config TEXT NOT NULL DEFAULT '{}',
    secrets TEXT NOT NULL DEFAULT '{}',  -- sealed with secret_store; never returned
    storage_id TEXT NOT NULL DEFAULT '', -- a warehouse's lakehouse connection
    is_default INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    last_test TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS models (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,          -- openai (any OpenAI-compatible endpoint), anthropic, bedrock
    config TEXT NOT NULL DEFAULT '{}',
    secrets TEXT NOT NULL DEFAULT '{}',  -- sealed with secret_store; never returned
    is_default INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    last_test TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS model_uses (
    purpose TEXT PRIMARY KEY,
    model_id TEXT NOT NULL DEFAULT '',   -- blank: the default model
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS datasets (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,              -- structured or unstructured
    owner TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'private',
    current_version INTEGER NOT NULL DEFAULT 0,
    lakehouse_id TEXT NOT NULL DEFAULT '',
    warehouse_id TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'upload',  -- upload, registered, view
    view_sql TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS shares (
    dataset_id TEXT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    username TEXT NOT NULL,
    role TEXT NOT NULL,              -- viewer or editor
    PRIMARY KEY (dataset_id, username)
);
CREATE TABLE IF NOT EXISTS versions (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    mode TEXT NOT NULL,              -- create, replace, append, merge
    status TEXT NOT NULL DEFAULT 'ready',
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    format TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    rows INTEGER NOT NULL DEFAULT 0,
    tables TEXT NOT NULL DEFAULT '[]',       -- [{name, identifier, location, snapshot_id, rows, columns}]
    object TEXT NOT NULL DEFAULT '{}',       -- raw object for unstructured content
    extraction TEXT NOT NULL DEFAULT '{}',   -- status, needs_ocr, metadata
    profile TEXT NOT NULL DEFAULT '{}',
    validation TEXT NOT NULL DEFAULT '{}',
    lineage TEXT NOT NULL DEFAULT '{}',
    UNIQUE (dataset_id, number)
);
CREATE INDEX IF NOT EXISTS versions_sha ON versions(sha256);
CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    filename TEXT NOT NULL,
    size INTEGER NOT NULL,
    received INTEGER NOT NULL DEFAULT 0,
    next_chunk INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'receiving',  -- receiving, analysed, committed, failed
    sha256 TEXT NOT NULL DEFAULT '',
    analysis TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    username TEXT NOT NULL,
    surface TEXT NOT NULL,
    action TEXT NOT NULL,
    dataset_id TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_at ON audit(at);
CREATE TABLE IF NOT EXISTS fingerprints (
    dataset_id TEXT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    version_id TEXT NOT NULL,
    column_name TEXT NOT NULL,       -- '' for the dataset as a whole
    data_type TEXT NOT NULL DEFAULT '',
    rows INTEGER NOT NULL DEFAULT 0,
    distinct_count INTEGER NOT NULL DEFAULT 0,
    null_count INTEGER NOT NULL DEFAULT 0,
    is_key INTEGER NOT NULL DEFAULT 0,
    minhash TEXT NOT NULL DEFAULT '[]',
    sample TEXT NOT NULL DEFAULT '[]',
    stats TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (dataset_id, column_name)
);
CREATE TABLE IF NOT EXISTS lsh (
    band TEXT NOT NULL,
    dataset_id TEXT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    column_name TEXT NOT NULL,
    PRIMARY KEY (band, dataset_id, column_name)
);
CREATE TABLE IF NOT EXISTS relationships (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,      -- similar, joinable, foreign_key, duplicate, version_of, mentions
    a_dataset TEXT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    a_column TEXT NOT NULL DEFAULT '',
    b_dataset TEXT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    b_column TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL,
    evidence TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'suggested',  -- suggested, pending, confirmed, rejected
    decided_by TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (kind, a_dataset, a_column, b_dataset, b_column)
);
CREATE TABLE IF NOT EXISTS guidance (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    signature TEXT NOT NULL,
    question TEXT NOT NULL,
    datasets TEXT NOT NULL DEFAULT '[]',
    subject TEXT NOT NULL DEFAULT '{}',
    evidence TEXT NOT NULL DEFAULT '{}',
    options TEXT NOT NULL DEFAULT '[]',
    recommended TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',   -- open, answered
    answer TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at REAL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS guidance_status ON guidance(status);
CREATE TABLE IF NOT EXISTS rules (
    signature TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    answer TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    guidance_id TEXT NOT NULL DEFAULT '',
    uses INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS collections (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'proposed',  -- proposed, active, dismissed
    confidence REAL NOT NULL DEFAULT 0,
    evidence TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS collection_members (
    collection_id TEXT NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    dataset_id TEXT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    PRIMARY KEY (collection_id, dataset_id)
);
CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,       -- append, new_version, unified_view
    datasets TEXT NOT NULL DEFAULT '[]',
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'proposed',  -- proposed, applied, undone, rejected
    confidence REAL NOT NULL DEFAULT 0,
    evidence TEXT NOT NULL DEFAULT '{}',
    undo TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    applied_by TEXT NOT NULL DEFAULT '',
    applied_at REAL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    dataset_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',  -- queued, running, done, failed
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    finished_at REAL
);
"""


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    path = data_dir() / "catalog.db"
    key = str(path)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if key not in _ready or not path.exists():
        with _lock:
            conn.executescript(SCHEMA)
            conn.execute("PRAGMA journal_mode = WAL")
            _ready.add(key)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def reset_cache() -> None:
    """Forget which catalogs were initialised; tests that switch data directories call this."""
    _ready.clear()


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:16]}"


def now() -> float:
    return time.time()


def dumps(value) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def loads(text, default=None):
    if text in (None, ""):
        return default
    try:
        return json.loads(text)
    except ValueError:
        return default


def row(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> dict | None:
    found = conn.execute(sql, params).fetchone()
    return dict(found) if found else None


def rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(item) for item in conn.execute(sql, params).fetchall()]
