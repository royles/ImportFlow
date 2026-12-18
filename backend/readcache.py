"""In-memory caches that keep repeat reads off remote storage.

A table read is cached under (connection, table, snapshot id) and a query result under its SQL plus the snapshots of
every table it reads. A new version has a new snapshot, so a change made through ImportFlow is seen at once. Tables
that can change outside it (registered Iceberg tables, warehouse tables) are served from the cache for at most
TABLE_SECONDS / LIVE_SECONDS. Every caller still passes the access checks and the SQL guard before it reaches the cache.

IMPORTFLOW_CACHE_MB bounds the memory used by table data (default 256, 0 turns caching off).
"""

import threading
import time
from collections import OrderedDict

import pyarrow as pa

from backend.settings import env_int

LIVE_SECONDS = 60
TABLE_SECONDS = 300
RESULT_ENTRIES = 128

_lock = threading.Lock()
_tables: "OrderedDict[tuple, dict]" = OrderedDict()
_results: "OrderedDict[tuple, dict]" = OrderedDict()
_bytes = 0
stats = {"table_hits": 0, "table_misses": 0, "result_hits": 0, "result_misses": 0}


def budget() -> int:
    return env_int("CACHE_MB", 256, 0, 8192) * 1024 * 1024


def clear() -> None:
    global _bytes
    with _lock:
        _tables.clear()
        _results.clear()
        _bytes = 0
        for key in stats:
            stats[key] = 0


def _fresh(item: dict) -> bool:
    return item["expires"] is None or item["expires"] > time.monotonic()


def get_table(key: tuple, limit: int | None) -> pa.Table | None:
    """The cached rows for `key`, enough to answer `limit` (or all of them), or None."""
    if not budget():
        return None
    with _lock:
        item = _tables.get(key)
        if item is None or not _fresh(item):
            stats["table_misses"] += 1
            return None
        table = item["table"]
        if not item["complete"] and (limit is None or table.num_rows < limit):
            stats["table_misses"] += 1
            return None
        _tables.move_to_end(key)
        stats["table_hits"] += 1
    return table.slice(0, limit) if limit is not None and table.num_rows > limit else table


def put_table(key: tuple, table: pa.Table, limit: int | None, ttl: float | None = None) -> None:
    global _bytes
    size = table.nbytes
    if not budget() or size > budget() // 2:
        return
    complete = limit is None or table.num_rows < limit
    with _lock:
        old = _tables.pop(key, None)
        if old is not None:
            _bytes -= old["size"]
            if old["complete"] and not complete:
                _tables[key] = old
                _bytes += old["size"]
                return
        _tables[key] = {"table": table, "complete": complete, "size": size, "expires": time.monotonic() + ttl if ttl else None}
        _bytes += size
        while _bytes > budget() and len(_tables) > 1:
            _, evicted = _tables.popitem(last=False)
            _bytes -= evicted["size"]


def get_result(key: tuple) -> dict | None:
    if not budget():
        return None
    with _lock:
        item = _results.get(key)
        if item is None or not _fresh(item):
            stats["result_misses"] += 1
            return None
        _results.move_to_end(key)
        stats["result_hits"] += 1
        return item["value"]


def put_result(key: tuple, value: dict, ttl: float | None = None) -> None:
    if not budget():
        return
    with _lock:
        _results[key] = {"value": value, "expires": time.monotonic() + ttl if ttl else None}
        _results.move_to_end(key)
        while len(_results) > RESULT_ENTRIES:
            _results.popitem(last=False)
