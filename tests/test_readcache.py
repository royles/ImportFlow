"""Repeat reads are served from memory, and a new version is never served stale."""

import pyarrow as pa
import samples
from conftest import load

from backend import catalog, readcache


def rows(n):
    return pa.table({"a": list(range(n))})


def test_a_short_read_is_answered_from_a_longer_one_but_not_the_reverse():
    readcache.put_table(("k",), rows(100), 100)
    assert readcache.get_table(("k",), 10).num_rows == 10
    assert readcache.get_table(("k",), 200) is None
    readcache.put_table(("k",), rows(40), 200)
    assert readcache.get_table(("k",), 500).num_rows == 40
    readcache.put_table(("k",), rows(5), 5)
    assert readcache.get_table(("k",), None).num_rows == 40


def test_memory_is_bounded(monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_CACHE_MB", "1")
    for i in range(20):
        readcache.put_table((i,), pa.table({"a": list(range(30_000))}), None)
    assert sum(1 for i in range(20) if readcache.get_table((i,), None) is not None) < 20
    monkeypatch.setenv("IMPORTFLOW_CACHE_MB", "0")
    readcache.put_table(("off",), rows(3), None)
    assert readcache.get_table(("off",), None) is None


def test_expired_entries_are_dropped(monkeypatch):
    readcache.put_table(("t",), rows(3), None, ttl=60)
    assert readcache.get_table(("t",), None) is not None
    clock = readcache.time.monotonic()
    monkeypatch.setattr(readcache.time, "monotonic", lambda: clock + 61)
    assert readcache.get_table(("t",), None) is None


def test_queries_and_previews_repeat_from_memory(client, files, monkeypatch):
    load(client, samples.customers_csv(files), name="Customers")
    reads = []
    real = catalog.iceberg.read
    monkeypatch.setattr(catalog.iceberg, "read", lambda *a, **k: reads.append(1) or real(*a, **k))
    dataset = client.get("/api/datasets").json()["datasets"][0]["id"]
    readcache.clear()
    first = client.get(f"/api/datasets/{dataset}/preview", params={"rows": 25}).json()
    again = client.get(f"/api/datasets/{dataset}/preview", params={"rows": 10}).json()
    assert len(reads) == 1 and again["rows"] == first["rows"][:10]
    sql = {"sql": 'SELECT COUNT(*) AS n FROM "customers"'}
    one = client.post("/api/query", json=sql).json()
    two = client.post("/api/query", json=sql).json()
    assert one["rows"] == two["rows"] and two["cached"] is True and "cached" not in one


def test_a_new_version_is_not_served_from_the_old_snapshot(client, files):
    load(client, samples.customers_csv(files), name="Customers")
    sql = {"sql": 'SELECT COUNT(*) AS n FROM "customers"'}
    before = client.post("/api/query", json=sql).json()["rows"]
    dataset = client.get("/api/datasets").json()["datasets"][0]["id"]
    load(client, samples.customers_csv(files), dataset_id=dataset, mode="append")
    after = client.post("/api/query", json=sql).json()
    assert after["rows"] != before and "cached" not in after
