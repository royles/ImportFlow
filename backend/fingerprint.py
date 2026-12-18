"""Fingerprints: small, comparable summaries of every column and document.

For each column we keep its type, row/distinct/null counts, whether it looks like a key,
a MinHash signature of its distinct values (for Jaccard similarity), a sorted sample of
distinct values (for containment, which is what finds foreign keys), and summary stats.
For each table we keep a MinHash of row hashes (near-duplicate rows), and for each document
its content hash, a MinHash of its text shingles (near-duplicate files) and the entities
found in it (to link documents to table values).

Large tables are sampled (IMPORTFLOW_FINGERPRINT_ROWS, 200,000 rows by default), so the
cost of fingerprinting does not grow with the data. Values are normalised (trimmed, lower
case, whole floats written as integers) before hashing, so "42", "42.0" and " 42 " agree.
"""

import hashlib
import json
import re

import numpy as np
import pyarrow as pa

from backend import db, textmeta
from backend.settings import env_int

PERMUTATIONS = 64
BANDS, ROWS_PER_BAND = 16, 4
SAMPLE_VALUES = 2000
MAX_TERMS = 60_000
_PRIME = 4294967311  # the first prime above 2**32, so a*h + b stays below 2**64
_rng = np.random.default_rng(20261218)
_A = _rng.integers(1, 1 << 32, PERMUTATIONS, dtype=np.uint64)
_B = _rng.integers(0, 1 << 32, PERMUTATIONS, dtype=np.uint64)
_MAX = np.uint64(_PRIME)
_TOKEN = re.compile(r"[\w@][\w@.\-/&']*")
ROWS_KEY, ENTITIES_KEY, TEXT_KEY = "__rows__", "__entities__", "__text__"


def sample_rows() -> int:
    return env_int("FINGERPRINT_ROWS", 200_000, 1000, 50_000_000)


def normalise(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, float):
        if value != value:
            return None
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
    text = str(value).strip().lower()
    if not text or text in ("null", "none", "nan", "n/a", "na", "-"):
        return None
    if re.fullmatch(r"-?\d+\.0+", text):
        text = text.split(".")[0]
    return text


def _hash32(text: str) -> int:
    return int.from_bytes(hashlib.blake2b(text.encode(), digest_size=4).digest(), "big")


def minhash(values) -> list[int]:
    hashes = np.fromiter((_hash32(v) for v in values), dtype=np.uint64)
    if hashes.size == 0:
        return []
    signature = None
    for start in range(0, hashes.size, 20_000):
        block = hashes[start: start + 20_000]
        part = ((_A[:, None] * block[None, :] + _B[:, None]) % _MAX).min(axis=1)
        signature = part if signature is None else np.minimum(signature, part)
    return [int(v) for v in signature]


def terms(text: str, longest: int = 3) -> set[str]:
    """Normalised words and short phrases of a text, for spotting table values mentioned in it."""
    words = [w.strip(".-/'&").lower() for w in _TOKEN.findall(text)]
    words = [w for w in words if w]
    out: set[str] = set()
    for size in range(1, longest + 1):
        for i in range(len(words) - size + 1):
            out.add(" ".join(words[i: i + size]))
            if len(out) >= MAX_TERMS:
                return out
    return out


def jaccard(a: list[int], b: list[int]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return float(np.mean(np.array(a, dtype=np.uint64) == np.array(b, dtype=np.uint64)))


def bands(signature: list[int]) -> list[str]:
    if not signature:
        return []
    return [f"{i}:" + hashlib.blake2b(json.dumps(signature[i * ROWS_PER_BAND:(i + 1) * ROWS_PER_BAND]).encode(), digest_size=8).hexdigest()
            for i in range(BANDS)]


def containment(sample_a: list[str], distinct_a: int, sample_b: list[str]) -> float:
    """Share of A's values found in B, estimated from samples."""
    if not sample_a or not sample_b:
        return 0.0
    set_b = set(sample_b)
    found = sum(1 for v in sample_a if v in set_b)
    return found / len(sample_a)


def _kind(arrow_type) -> str:
    if pa.types.is_integer(arrow_type):
        return "integer"
    if pa.types.is_floating(arrow_type) or pa.types.is_decimal(arrow_type):
        return "number"
    if pa.types.is_temporal(arrow_type):
        return "date"
    if pa.types.is_boolean(arrow_type):
        return "boolean"
    return "text"


def column(name: str, data: pa.ChunkedArray) -> dict:
    values = data.to_pylist()
    normal = [normalise(v) for v in values]
    present = [v for v in normal if v is not None]
    distinct = sorted(set(present))
    kind = _kind(data.type)
    stats: dict = {"tokens": sorted(set(re.findall(r"[a-z0-9]+", name.lower())))}
    if kind in ("integer", "number") and present:
        numbers = np.array([float(v) for v in values if isinstance(v, (int, float)) and v == v], dtype=float)
        if numbers.size:
            stats.update(min=float(numbers.min()), max=float(numbers.max()), mean=float(numbers.mean()), std=float(numbers.std()))
    elif present:
        lengths = [len(v) for v in present[:5000]]
        stats.update(avg_length=sum(lengths) / len(lengths))
        if kind == "date":
            stats.update(min=distinct[0], max=distinct[-1])
    step = max(1, len(distinct) // SAMPLE_VALUES)
    is_key = len(present) >= 5 and len(distinct) == len(present) and len(present) >= 0.95 * len(values) and kind in ("integer", "text")
    return {
        "column_name": name, "data_type": kind, "rows": len(values), "distinct_count": len(distinct), "null_count": len(values) - len(present),
        "is_key": is_key, "minhash": minhash(distinct), "sample": distinct[::step][:SAMPLE_VALUES], "stats": stats,
    }


def rows_signature(table: pa.Table) -> dict:
    hashes = set()
    for row in table.to_pylist():
        hashes.add(hashlib.sha1(json.dumps([normalise(v) for v in row.values()], default=str).encode()).hexdigest())
    return {"column_name": ROWS_KEY, "data_type": "rows", "rows": table.num_rows, "distinct_count": len(hashes), "null_count": 0,
            "is_key": False, "minhash": minhash(hashes), "sample": [], "stats": {"columns": table.column_names}}


def shingles(text: str, size: int = 5) -> set[str]:
    words = re.findall(r"\w+", text.lower())
    return {" ".join(words[i: i + size]) for i in range(max(1, len(words) - size + 1))} if words else set()


def document(text: str, sha256: str, language: str = "") -> list[dict]:
    """The text's shingles (near-duplicate files), its entities, and its terms (values that tables may share)."""
    found = textmeta.entities(text, limit=5000)
    entities = sorted({n for n in (normalise(v) for v in textmeta.entity_values(found)) if n})
    words = shingles(text)
    vocabulary = sorted(terms(text))
    return [
        {"column_name": TEXT_KEY, "data_type": "text", "rows": 1, "distinct_count": len(words), "null_count": 0, "is_key": False,
         "minhash": minhash(words), "sample": vocabulary, "stats": {"sha256": sha256, "words": len(text.split()), "language": language}},
        {"column_name": ENTITIES_KEY, "data_type": "entities", "rows": len(entities), "distinct_count": len(entities), "null_count": 0,
         "is_key": False, "minhash": minhash(entities), "sample": entities[:SAMPLE_VALUES * 2], "stats": {}},
    ]


def save(dataset_id: str, version_id: str, prints: list[dict]) -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM fingerprints WHERE dataset_id = ?", (dataset_id,))
        conn.execute("DELETE FROM lsh WHERE dataset_id = ?", (dataset_id,))
        for item in prints:
            conn.execute(
                "INSERT OR REPLACE INTO fingerprints (dataset_id, version_id, column_name, data_type, rows, distinct_count, null_count, is_key, minhash, sample, stats) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (dataset_id, version_id, item["column_name"], item["data_type"], item["rows"], item["distinct_count"], item["null_count"],
                 int(item["is_key"]), json.dumps(item["minhash"]), json.dumps(item["sample"], default=str), json.dumps(item["stats"], default=str)),
            )
            for band in bands(item["minhash"]):
                conn.execute("INSERT OR IGNORE INTO lsh (band, dataset_id, column_name) VALUES (?, ?, ?)", (band, dataset_id, item["column_name"]))


def load(dataset_id: str) -> dict[str, dict]:
    with db.connect() as conn:
        items = db.rows(conn, "SELECT * FROM fingerprints WHERE dataset_id = ?", (dataset_id,))
    out = {}
    for item in items:
        item["minhash"] = json.loads(item["minhash"])
        item["sample"] = json.loads(item["sample"])
        item["stats"] = json.loads(item["stats"])
        item["is_key"] = bool(item["is_key"])
        out[item["column_name"]] = item
    return out
