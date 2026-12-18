"""The dataset catalog: list, describe, preview, share, version history and downloads."""

import csv
import io
import re
import tempfile
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from backend import access, audit, connections, db, engine, readcache, security
from backend.errors import BadRequest, NotFound
from backend.settings import staging_dir
from backend.storage import iceberg
from backend.storage.objects import safe_name


def _counts(conn, dataset_id: str) -> dict:
    visible = access.visible_ids(conn)
    links = [r for r in db.rows(conn, "SELECT a_dataset, b_dataset FROM relationships WHERE (a_dataset = ? OR b_dataset = ?) AND status != 'rejected'",
                                (dataset_id, dataset_id)) if r["a_dataset"] in visible and r["b_dataset"] in visible]
    return {"links": len(links)}


def public(conn, dataset: dict, detail: bool = False) -> dict:
    version = db.row(conn, "SELECT * FROM versions WHERE dataset_id = ? AND number = ?", (dataset["id"], dataset["current_version"]))
    tables = db.loads(version["tables"], []) if version else []
    out = {
        "id": dataset["id"], "name": dataset["name"], "slug": dataset["slug"], "description": dataset["description"], "kind": dataset["kind"],
        "owner": dataset["owner"], "visibility": dataset["visibility"], "origin": dataset["origin"], "tags": db.loads(dataset["tags"], []),
        "current_version": dataset["current_version"], "lakehouse_id": dataset["lakehouse_id"], "warehouse_id": dataset["warehouse_id"],
        "created_at": dataset["created_at"], "updated_at": dataset["updated_at"],
        "rows": version["rows"] if version else 0, "format": version["format"] if version else "",
        "filename": version["filename"] if version else "",
        "tables": [{"name": t["name"], "sheet": t.get("sheet", ""), "rows": t.get("rows", 0), "identifier": t.get("identifier", ""),
                    "location": t.get("location", ""), "metadata_location": t.get("metadata_location", ""),
                    "snapshot_id": t.get("snapshot_id"), "metadata": bool(t.get("metadata")), "columns": t.get("columns", []), "cdw": t.get("cdw"),
                    "source_metadata": t.get("source_metadata") or {}} for t in tables],
        "can_edit": _can_edit(conn, dataset), **_counts(conn, dataset["id"]),
    }
    if version and dataset["kind"] == "unstructured":
        extraction = db.loads(version["extraction"], {})
        out["document"] = {"object": db.loads(version["object"], {}), "status": extraction.get("status", ""), "needs_ocr": bool(extraction.get("needs_ocr")),
                           "properties": extraction.get("properties", {}), "insight": extraction.get("insight", {}), "notes": extraction.get("notes", [])}
    if detail:
        out["versions"] = [_version_public(v) for v in db.rows(conn, "SELECT * FROM versions WHERE dataset_id = ? ORDER BY number DESC", (dataset["id"],))]
        out["shares"] = db.rows(conn, "SELECT username, role FROM shares WHERE dataset_id = ? ORDER BY username", (dataset["id"],)) if access.is_owner(dataset) else []
        out["profile"] = db.loads(version["profile"], {}) if version else {}
        out["validation"] = db.loads(version["validation"], {}) if version else {}
        if dataset["origin"] == "view":
            out["view_sql"] = dataset["view_sql"]
    return out


def _version_public(v: dict) -> dict:
    return {"number": v["number"], "mode": v["mode"], "status": v["status"], "created_by": v["created_by"], "created_at": v["created_at"],
            "filename": v["filename"], "format": v["format"], "size": v["size"], "sha256": v["sha256"], "rows": v["rows"],
            "lineage": db.loads(v["lineage"], {}), "object": db.loads(v["object"], {})}


def _can_edit(conn, dataset: dict) -> bool:
    try:
        access.get_editable(conn, dataset["id"])
        return True
    except Exception:
        return False


def list_datasets(kind: str = "", search: str = "") -> list[dict]:
    with db.connect() as conn:
        where, params = access.visible_sql("d")
        sql = f"SELECT d.* FROM datasets d WHERE {where}"
        if kind:
            sql += " AND d.kind = ?"
            params = (*params, kind)
        if search:
            sql += " AND (lower(d.name) LIKE ? OR lower(d.description) LIKE ?)"
            params = (*params, f"%{search.lower()}%", f"%{search.lower()}%")
        return [public(conn, item) for item in db.rows(conn, sql + " ORDER BY d.updated_at DESC LIMIT 1000", params)]


def get_dataset(dataset_id: str) -> dict:
    with db.connect() as conn:
        return public(conn, access.get_visible(conn, dataset_id), detail=True)


def update_dataset(dataset_id: str, payload: dict) -> dict:
    with db.connect() as conn:
        dataset = access.get_editable(conn, dataset_id)
        fields = {}
        if "name" in payload:
            name = str(payload["name"] or "").strip()[:120]
            if not name:
                raise BadRequest("Give the dataset a name.")
            fields["name"] = name
        if "description" in payload:
            fields["description"] = str(payload["description"] or "")[:2000]
        if "tags" in payload:
            fields["tags"] = db.dumps([str(t)[:40] for t in payload["tags"] or []][:20])
        if "visibility" in payload:
            if not access.is_owner(dataset):
                raise BadRequest("Only the owner or an admin can change who sees a dataset.")
            fields["visibility"] = security.check_visibility(payload["visibility"])
        if "owner" in payload:
            fields["owner"] = security.check_new_owner(payload["owner"])
        if fields:
            fields["updated_at"] = db.now()
            conn.execute(f"UPDATE datasets SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", (*fields.values(), dataset["id"]))
    audit.record("dataset.update", dataset["id"], changed=sorted(k for k in fields if k != "updated_at"))
    return get_dataset(dataset["id"])


def set_share(dataset_id: str, username: str, role: str) -> dict:
    from backend.security import store

    with db.connect() as conn:
        dataset = access.get_visible(conn, dataset_id)
        if not access.is_owner(dataset):
            raise BadRequest("Only the owner or an admin can share a dataset.")
        name = str(username or "").strip()
        if role == "none":
            conn.execute("DELETE FROM shares WHERE dataset_id = ? AND username = ?", (dataset["id"], name))
        else:
            if role not in access.ROLES:
                raise BadRequest("Share as viewer or editor, or none to stop sharing.")
            if security.enabled() and store.get_user(name) is None:
                raise BadRequest(f"There is no user named {name!r}.")
            conn.execute("INSERT INTO shares (dataset_id, username, role) VALUES (?, ?, ?) ON CONFLICT DO UPDATE SET role = excluded.role",
                         (dataset["id"], name, role))
    audit.record("dataset.share", dataset["id"], username=name, role=role)
    return get_dataset(dataset["id"])


def delete_dataset(dataset_id: str, purge: bool = False) -> None:
    """Remove a dataset from the catalog. With `purge`, its Iceberg tables are dropped too; raw objects are kept, since
    another dataset may hold the same content."""
    with db.connect() as conn:
        dataset = access.get_editable(conn, dataset_id)
        if not access.is_owner(dataset):
            raise BadRequest("Only the owner or an admin can delete a dataset.")
        versions = db.rows(conn, "SELECT tables FROM versions WHERE dataset_id = ?", (dataset["id"],))
    if purge and dataset["origin"] != "registered":
        for version in versions[-1:]:
            for table in db.loads(version["tables"], []):
                try:
                    lakehouse = connections.record(table["lakehouse_id"])
                    iceberg.drop(connections.catalog_for(lakehouse), table["identifier"])
                except Exception:
                    pass
    with db.connect() as conn:
        conn.execute("DELETE FROM datasets WHERE id = ?", (dataset["id"],))
        conn.execute("DELETE FROM guidance WHERE datasets LIKE ? AND status = 'open'", (f'%"{dataset["id"]}"%',))
    audit.record("dataset.delete", dataset["id"], name=dataset["name"], purge=purge)


# --- reading data ---------------------------------------------------------------------------

def _table(dataset_id: str, table: str = "") -> tuple[dict, dict]:
    with db.connect() as conn:
        dataset = access.get_visible(conn, dataset_id)
        version = db.row(conn, "SELECT * FROM versions WHERE dataset_id = ? AND number = ?", (dataset["id"], dataset["current_version"]))
    if dataset["origin"] == "view":
        return dataset, {"name": dataset["slug"], "view": True}
    tables = db.loads(version["tables"], []) if version else []
    if not tables:
        raise NotFound("This dataset has no tables.")
    chosen = next((t for t in tables if t["name"] == table or t.get("sheet") == table), None) if table else tables[0]
    if chosen is None:
        raise NotFound(f"There is no table {table!r} in this dataset.")
    return dataset, chosen


def cache_key(entry: dict) -> tuple[tuple, float] | None:
    """What identifies this table's data in the read cache, and for how long it may be served."""
    if entry.get("registered") == "cdw":
        return ("cdw", entry.get("connection_id"), entry.get("table")), readcache.LIVE_SECONDS
    if entry.get("snapshot_id") and entry.get("lakehouse_id") and entry.get("identifier"):
        return ("iceberg", entry["lakehouse_id"], entry["identifier"], entry["snapshot_id"]), readcache.TABLE_SECONDS
    return None


def read_table(entry: dict, limit: int | None = None, snapshot_id: int | None = None) -> pa.Table:
    key = cache_key(entry) if snapshot_id is None else None
    if key:
        hit = readcache.get_table(key[0], limit)
        if hit is not None:
            return hit
    if entry.get("registered") == "cdw":
        from backend import sources

        data = sources.read_registered(entry, limit)
    else:
        lakehouse = connections.record(entry["lakehouse_id"])
        data = iceberg.read(connections.catalog_for(lakehouse), entry["identifier"], limit=limit, snapshot_id=snapshot_id)
    if key:
        readcache.put_table(key[0], data, limit, ttl=key[1])
    return data


def preview(dataset_id: str, table: str = "", rows: int = 50) -> dict:
    rows = max(1, min(int(rows or 50), 1000))
    dataset, entry = _table(dataset_id, table)
    if entry.get("view"):
        from backend import query

        result = query.run(f'SELECT * FROM "{dataset["slug"]}"', rows)
        return {"table": dataset["slug"], **result}
    data = read_table(entry, limit=rows)
    return {"table": entry["name"], "columns": [{"name": f.name, "type": str(f.type)} for f in data.schema], "rows": engine.rows_of(data, rows),
            "total_rows": entry.get("rows", data.num_rows)}


def profile(dataset_id: str, table: str = "") -> dict:
    dataset, entry = _table(dataset_id, table)
    with db.connect() as conn:
        version = db.row(conn, "SELECT profile FROM versions WHERE dataset_id = ? AND number = ?", (dataset["id"], dataset["current_version"]))
    saved = db.loads(version["profile"], {}) if version else {}
    if entry.get("view"):
        raise BadRequest("Views are profiled from their source datasets.")
    return saved.get(entry["name"]) or engine.profile(read_table(entry))


def _cell(value):
    text = "" if value is None else str(value)
    return "'" + text if text.lstrip()[:1] in ("=", "+", "-", "@") or text[:1] in ("\t", "\r") else text


def download(dataset_id: str, table: str = "", fmt: str = "csv") -> tuple[bytes, str, str]:
    if fmt not in ("csv", "parquet"):
        raise BadRequest("format must be csv or parquet.")
    dataset, entry = _table(dataset_id, table)
    if entry.get("view"):
        raise BadRequest("Download the source datasets of a view, or query it.")
    data = read_table(entry)
    audit.record("dataset.download", dataset["id"], table=entry["name"], format=fmt, rows=data.num_rows)
    if fmt == "parquet":
        sink = pa.BufferOutputStream()
        pq.write_table(data, sink)
        return sink.getvalue().to_pybytes(), "application/vnd.apache.parquet", f"{entry['name']}.parquet"
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(data.column_names)
    for row in data.to_pylist():
        writer.writerow([_cell(engine.jsonable(v)) for v in row.values()])
    return out.getvalue().encode(), "text/csv", f"{entry['name']}.csv"


def raw_object(dataset_id: str, version: int = 0) -> tuple[Path, str, str]:
    """The original file of a version, copied to a temporary file. The caller deletes it."""
    with db.connect() as conn:
        dataset = access.get_visible(conn, dataset_id)
        found = db.row(conn, "SELECT * FROM versions WHERE dataset_id = ? AND number = ?", (dataset["id"], version or dataset["current_version"]))
    obj = db.loads(found["object"], {}) if found else {}
    if not obj.get("key"):
        raise NotFound("This version has no stored original file.")
    store = connections.store_for(connections.record(obj["lakehouse_id"]))
    handle, name = tempfile.mkstemp(dir=staging_dir(), prefix="dl-")
    import os

    os.close(handle)
    store.download(obj["key"], Path(name))
    audit.record("dataset.raw_download", dataset["id"], version=found["number"], object_key=obj["key"])
    return Path(name), found["content_type"] or "application/octet-stream", safe_name(found["filename"])


def document_text(dataset_id: str, content_id: str = "") -> dict:
    """The text of each page of a document dataset's item (the latest when `content_id` is blank)."""
    dataset, entry = _table(dataset_id, "pages")
    if dataset["kind"] != "unstructured":
        raise BadRequest("Only document datasets have page text.")
    data = read_table(entry)
    rows = data.to_pylist()
    if not content_id:
        with db.connect() as conn:
            content_id = conn.execute("SELECT sha256 FROM versions WHERE dataset_id = ? ORDER BY number DESC LIMIT 1", (dataset["id"],)).fetchone()[0]
    if not re.fullmatch(r"[0-9a-f]{64}", content_id or ""):
        raise BadRequest("content_id is a SHA-256 in hex.")
    pages = sorted((r for r in rows if r["content_id"] == content_id), key=lambda r: r["page"])
    return {"content_id": content_id, "pages": [{"page": r["page"], "text": r["text"]} for r in pages]}


def readable_tables() -> list[dict]:
    """Every table the caller may query: [{dataset, name, entry, columns}]."""
    out = []
    with db.connect() as conn:
        where, params = access.visible_sql("d")
        for dataset in db.rows(conn, f"SELECT d.* FROM datasets d WHERE {where}", params):
            if dataset["origin"] == "view":
                out.append({"dataset": dataset, "name": dataset["slug"], "entry": {"view": True}, "columns": []})
                continue
            version = db.row(conn, "SELECT tables FROM versions WHERE dataset_id = ? AND number = ?", (dataset["id"], dataset["current_version"]))
            for entry in db.loads(version["tables"], []) if version else []:
                out.append({"dataset": dataset, "name": entry["name"], "entry": entry, "columns": entry.get("columns", [])})
    return out
