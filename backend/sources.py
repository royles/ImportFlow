"""Bring data that already exists into the catalog, so it can be found, queried and matched.

- An Iceberg table in a lakehouse connection is registered in place: the catalog points
  at it and reads it; ImportFlow never writes to it.
- A table in a Cloudera Data Warehouse is registered in place and read through the warehouse
  (up to IMPORTFLOW_QUERY_SCAN_ROWS rows for queries and a sample for matching).
- A file (object) in a lakehouse is imported like an upload: it is classified, analysed and
  stored as a dataset, with the source URI kept in its lineage.

Only admins browse connections and register sources, since a connection can reach data
that individual users are not otherwise given.
"""

import re
import tempfile
from pathlib import Path

import pyarrow as pa

from backend import audit, connections, db, dialects, ingest, security
from backend.errors import BadRequest
from backend.settings import staging_dir
from backend.storage import iceberg
from backend.storage.objects import check_key


def browse(connection_id: str, prefix: str = "") -> dict:
    current = connections.usable_any(connection_id)
    if current["role"] == "lakehouse":
        store = connections.store_for(current)
        cat = connections.catalog_for(current)
        ns = connections.namespace_for(current)
        registered = _registered_identifiers()
        tables = [{"identifier": t, "registered": t in registered} for t in iceberg.list_tables(cat, ns)]
        prefix = check_key(prefix) if prefix else ""
        objects = [o for o in store.list(prefix, limit=500) if not o["key"].startswith(("raw/", "staging/", "iceberg/", "warehouse/"))]
        return {"connection": current["id"], "role": "lakehouse", "namespace": ns, "tables": tables, "objects": objects}
    if current["type"] == "local":
        return {"connection": current["id"], "role": "warehouse", "tables": [], "note": "The local warehouse holds only what ImportFlow stored."}
    wh = connections.warehouse_for(current)
    return {"connection": current["id"], "role": "warehouse", "database": wh.database, "tables": [{"identifier": t} for t in wh.list_tables()]}


def _registered_identifiers() -> set[str]:
    with db.connect() as conn:
        found = set()
        for item in db.rows(conn, "SELECT v.tables FROM versions v JOIN datasets d ON d.id = v.dataset_id AND d.current_version = v.number WHERE d.origin = 'registered'"):
            found |= {t.get("identifier", "") for t in db.loads(item["tables"], [])}
    return found


def _table_name(text: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:60] or "table"
    return base if not base[0].isdigit() else "t_" + base


def register(connection_id: str, payload: dict) -> dict:
    current = connections.usable_any(connection_id)
    kind = payload.get("kind")
    if kind == "object":
        return _import_object(current, str(payload.get("key") or ""), payload)
    identifier = str(payload.get("identifier") or "").strip()
    if not identifier:
        raise BadRequest("Give the table to register.")
    if current["role"] == "lakehouse":
        cat = connections.catalog_for(current)
        table = iceberg.load(cat, identifier)
        schema = table.schema().as_arrow()
        snapshot = table.current_snapshot()
        rows = int(snapshot.summary.additional_properties.get("total-records", 0)) if snapshot and snapshot.summary else 0
        entry = {"identifier": identifier, "location": table.location(), "metadata_location": table.metadata_location,
                 "snapshot_id": snapshot.snapshot_id if snapshot else None, "rows": rows, "lakehouse_id": current["id"]}
        lakehouse_id, warehouse_id = current["id"], ""
    else:
        if current["type"] == "local":
            raise BadRequest("Register tables from a Cloudera Data Warehouse connection or an Iceberg catalog.")
        if not dialects.safe_identifier(identifier):
            raise BadRequest("The table name is not a plain name.")
        wh = connections.warehouse_for(current)
        columns = wh.describe(identifier)
        schema = pa.schema([(c["name"], pa.string()) for c in columns])
        entry = {"identifier": f"{wh.database}.{identifier}", "registered": "cdw", "connection_id": current["id"], "database": wh.database,
                 "table": identifier, "rows": 0, "column_types": columns}
        lakehouse_id, warehouse_id = "", current["id"]
    name = str(payload.get("name") or identifier.split(".")[-1]).strip()[:120]
    with db.connect() as conn:
        dataset_id = db.new_id("d")
        slug = ingest.slugify(name, conn)
        conn.execute(
            "INSERT INTO datasets (id, name, slug, description, kind, owner, visibility, lakehouse_id, warehouse_id, origin, current_version, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'structured', ?, ?, ?, ?, 'registered', 1, ?, ?)",
            (dataset_id, name, slug, str(payload.get("description") or f"Registered from {current['name']}: {identifier}")[:2000], security.new_owner(),
             security.check_visibility(payload.get("visibility")), lakehouse_id, warehouse_id, db.now(), db.now()),
        )
        entry = {**entry, "name": slug, "sheet": identifier, "columns": [{"name": f.name, "type": str(f.type)} for f in schema]}
        conn.execute(
            "INSERT INTO versions (id, dataset_id, number, mode, created_by, created_at, format, rows, tables, lineage) VALUES (?, ?, 1, 'register', ?, ?, ?, ?, ?, ?)",
            (db.new_id("v"), dataset_id, security.new_owner(), db.now(), "iceberg" if lakehouse_id else current["type"], entry["rows"], db.dumps([entry]),
             db.dumps({"registered_from": {"connection": current["id"], "identifier": identifier}})),
        )
    audit.record("source.register", dataset_id, connection=current["id"], identifier=identifier)
    from backend import catalog, jobs

    jobs.submit("link", dataset_id)
    return catalog.get_dataset(dataset_id)


def _import_object(current: dict, key: str, payload: dict) -> dict:
    if current["role"] != "lakehouse":
        raise BadRequest("Files are imported from lakehouse connections.")
    key = check_key(key)
    store = connections.store_for(current)
    head = store.head(key)
    if head is None:
        raise BadRequest("There is no such object.")
    with tempfile.TemporaryDirectory(dir=staging_dir()) as temp:
        local = Path(temp) / "object"
        store.download(key, local)
        upload = ingest.start(Path(key).name, local.stat().st_size)
        local.replace(ingest._path(upload["id"]))
    with db.connect() as conn:
        conn.execute("UPDATE uploads SET received = size, next_chunk = 1 WHERE id = ?", (upload["id"],))
    ingest.finish(upload["id"])
    result = ingest.commit(upload["id"], {"name": payload.get("name") or Path(key).stem, "visibility": payload.get("visibility"),
                                           "lakehouse_id": current["id"], "source": {"imported_from": store.uri(key), "connection": current["id"]}})
    audit.record("source.import_object", result["dataset"]["id"], connection=current["id"], key=key)
    return result["dataset"]


def read_registered(entry: dict, limit: int | None = None) -> pa.Table:
    current = connections.record(entry["connection_id"])
    wh = connections.warehouse_for(current)
    names, rows = wh.sample(entry["table"], limit or 100_000)
    columns = list(zip(*rows)) if rows else [[] for _ in names]
    return pa.table({name: pa.array([None if v is None else v for v in col]) for name, col in zip(names, columns)})
