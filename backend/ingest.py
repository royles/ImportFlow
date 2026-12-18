"""Uploads, from the first byte to a dataset in the catalog.

1. `start` opens an upload session. The browser sends the file in chunks (`add_chunk`),
   in order, to a staging file named by the session id; the client's file name is only
   kept as a label. API clients may send a small file in one request (`stage_bytes`).
2. `finish` checks the size and SHA-256, classifies the file and analyses it: sheets,
   header rows, column names and types, preview rows, profile, or for a document its
   properties, text and insight.
3. `commit` writes the data where it belongs and records it. Structured data becomes
   Iceberg tables through the chosen warehouse connection; unstructured content is
   stored as a raw object in the chosen lakehouse, with its extracted metadata written
   as Iceberg tables beside it. Linkage runs afterwards, in the background, and never
   blocks or undoes the upload.
"""

import json
import os
import re
import tempfile
import threading
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from backend import access, audit, classify, connections, db, engine, formats, infer, security
from backend.errors import BadRequest, Forbidden, NotFound
from backend.settings import chunk_bytes, max_upload_bytes, staging_dir, staging_hours
from backend.storage import cdw, iceberg
from backend.storage.objects import raw_key, safe_name, sha256_file

MODES = ("create", "replace", "append")
_ID = re.compile(r"^u[0-9a-f]{16}$")
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(upload_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(upload_id, threading.Lock())


def _path(upload_id: str, suffix: str = ".part") -> Path:
    if not _ID.match(upload_id or ""):
        raise NotFound("No such upload.")
    return staging_dir() / f"{upload_id}{suffix}"


def _owned(conn, upload_id: str) -> dict:
    found = db.row(conn, "SELECT * FROM uploads WHERE id = ?", (upload_id,))
    if found is None or (found["owner"] != security.current_user() and not security.is_admin()):
        raise NotFound("No such upload.")
    return found


def public(upload: dict) -> dict:
    return {
        "id": upload["id"], "filename": upload["filename"], "size": upload["size"], "received": upload["received"],
        "next_chunk": upload["next_chunk"], "status": upload["status"], "sha256": upload["sha256"],
        "chunk_size": chunk_bytes(), "analysis": db.loads(upload["analysis"], {}), "expires_at": upload["expires_at"],
    }


def purge_expired() -> int:
    """Delete uploads that were never committed in time, and stray staging files."""
    with db.connect() as conn:
        stale = [row["id"] for row in db.rows(conn, "SELECT id FROM uploads WHERE expires_at < ? AND status != 'committed'", (db.now(),))]
        conn.execute("DELETE FROM uploads WHERE expires_at < ?", (db.now(),))
    for upload_id in stale:
        for suffix in (".part", ".extract.json"):
            _path(upload_id, suffix).unlink(missing_ok=True)
    return len(stale)


# --- receiving ------------------------------------------------------------------------------

def start(filename: str, size: int) -> dict:
    label = safe_name(filename)
    if not filename or not str(filename).strip():
        raise BadRequest("Give the file's name.")
    try:
        size = int(size)
    except (TypeError, ValueError):
        raise BadRequest("Give the file's size in bytes.") from None
    if size <= 0:
        raise BadRequest("The file is empty.")
    if size > max_upload_bytes():
        raise BadRequest(f"The file is {size / 1e6:.0f} MB; the most one upload may carry is {max_upload_bytes() // (1024 * 1024)} MB (IMPORTFLOW_MAX_UPLOAD_MB).")
    extension = Path(label).suffix.lower()
    if extension and extension not in formats.supported_extensions():
        raise BadRequest(f"{extension} files are not supported. Supported: {', '.join(formats.supported_extensions())}.")
    purge_expired()
    upload_id = db.new_id("u")
    fd = os.open(_path(upload_id), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO uploads (id, owner, filename, size, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            (upload_id, security.current_user(), label, size, db.now(), db.now() + staging_hours() * 3600),
        )
        return public(_owned(conn, upload_id))


def add_chunk(upload_id: str, index: int, data: bytes) -> dict:
    if len(data) > chunk_bytes():
        raise BadRequest(f"Chunks must be {chunk_bytes() // (1024 * 1024)} MB or smaller.")
    if not data:
        raise BadRequest("The chunk is empty.")
    with _lock(upload_id):
        with db.connect() as conn:
            upload = _owned(conn, upload_id)
            if upload["status"] != "receiving":
                raise BadRequest("This upload is already complete.")
            if index < upload["next_chunk"]:
                return public(upload)  # a retried chunk that already arrived
            if index != upload["next_chunk"]:
                raise BadRequest(f"Send chunk {upload['next_chunk']} next.")
            if upload["received"] + len(data) > upload["size"]:
                raise BadRequest("More data arrived than the size given at the start.")
            with open(_path(upload_id), "ab") as handle:
                handle.write(data)
            conn.execute("UPDATE uploads SET received = received + ?, next_chunk = next_chunk + 1 WHERE id = ?", (len(data), upload_id))
            return public(_owned(conn, upload_id))


def stage_bytes(filename: str, data: bytes, options: dict | None = None) -> dict:
    """A whole small file in one call, for API and MCP clients. Returns the analysed upload."""
    upload = start(filename, len(data))
    offset, index = 0, 0
    while offset < len(data):
        add_chunk(upload["id"], index, data[offset: offset + chunk_bytes()])
        offset, index = offset + chunk_bytes(), index + 1
    return finish(upload["id"], "", options or {})


def stage_stream(filename: str, size: int, stream, options: dict | None = None) -> dict:
    """A whole file from a file-like object (a multipart upload), copied to staging in chunks."""
    upload = start(filename, size)
    index = 0
    while True:
        block = stream.read(chunk_bytes())
        if not block:
            break
        add_chunk(upload["id"], index, block)
        index += 1
    return finish(upload["id"], "", options or {})


def finish(upload_id: str, sha256: str = "", options: dict | None = None) -> dict:
    with _lock(upload_id):
        with db.connect() as conn:
            upload = _owned(conn, upload_id)
        if upload["status"] == "receiving":
            if upload["received"] != upload["size"]:
                raise BadRequest(f"Only {upload['received']} of {upload['size']} bytes arrived. Send chunk {upload['next_chunk']} next.")
            digest = sha256_file(_path(upload_id))
            if sha256 and sha256.lower() != digest:
                raise BadRequest("The file's SHA-256 does not match what the browser sent. Upload it again.")
            with db.connect() as conn:
                conn.execute("UPDATE uploads SET sha256 = ?, status = 'received' WHERE id = ?", (digest, upload_id))
    return analyse(upload_id, options or {})


# --- analysis -------------------------------------------------------------------------------

_ARROW_TO_SQL = [
    (pa.types.is_boolean, "BOOLEAN"), (pa.types.is_integer, "BIGINT"), (pa.types.is_floating, "DOUBLE"),
    (pa.types.is_decimal, "DECIMAL(38,6)"), (pa.types.is_date, "DATE"), (pa.types.is_timestamp, "TIMESTAMP"),
]


def _sql_type(arrow_type) -> str:
    return next((name for test, name in _ARROW_TO_SQL if test(arrow_type)), "VARCHAR")


def _columns(sheet: formats.Sheet) -> list[dict]:
    width = sheet.table.num_columns
    names = infer.column_names(sheet.header, width)
    out = []
    for index in range(width):
        source = f"c{index}"
        column = sheet.table.column(source)
        label = sheet.header[index] if index < len(sheet.header) else ""
        if sheet.typed:
            guess = {"type": _sql_type(column.type), "format": "", "confidence": 1.0, "nulls": column.null_count, "mismatches": 0,
                     "examples": [engine.jsonable(v) for v in column.slice(0, 5).to_pylist()]}
        else:
            guess = infer.infer_column(column.slice(0, 5000).to_pylist())
        out.append({"source": source, "label": label or names[index], "name": names[index], "include": True, **guess})
    return out


def _analyse_file(path: Path, filename: str, options: dict) -> dict:
    found = classify.classify(path, filename, options.get("format", ""))
    kind = options.get("kind") or found["kind"]
    handler = formats.get(found["format"])
    result = {"classification": found, "kind": found["kind"], "format": found["format"]}
    if found["kind"] == formats.STRUCTURED:
        sheets = handler.read(path, {**options, "filename": filename})
        if not sheets:
            raise BadRequest("No rows were found in the file.")
        result["sheets"] = [{
            "name": sheet.name, "header_row": sheet.header_row, "header_confidence": sheet.header_confidence,
            "rows": sheet.total_rows, "truncated": sheet.truncated, "notes": sheet.notes, "include": True,
            "columns": _columns(sheet), "preview": engine.rows_of(sheet.table, 20), "interpretation": _interpretation(sheet),
        } for sheet in sheets]
    else:
        extracted = handler.extract(path, options)
        result["document"] = _document_summary(extracted)
        result["_extracted"] = extracted
    if kind != found["kind"]:
        result["kind_requested"] = kind
    return result


def _interpretation(sheet: formats.Sheet) -> dict:
    """What was read from the top of the sheet: where the table starts and the metadata lines above it."""
    plan = sheet.plan or {}
    return {"source": plan.get("source", ""), "model": plan.get("model", ""), "confidence": plan.get("confidence", 0), "table_start": sheet.table_start,
            "header_row": sheet.header_row, "metadata": plan.get("metadata", []), "properties": plan.get("properties", {}), "title": plan.get("title", ""),
            "summary": plan.get("summary", ""), "tags": plan.get("tags", []), "notes": plan.get("notes", [])}


def _document_summary(extracted: dict) -> dict:
    insight = extracted.get("insight") or {}
    return {
        "status": extracted.get("status", ""), "error": extracted.get("error", ""), "properties": extracted.get("properties", {}),
        "needs_ocr": bool(extracted.get("needs_ocr")), "scanned_pages": extracted.get("scanned_pages", []), "notes": extracted.get("notes", []),
        "language": insight.get("language", ""), "summary": insight.get("summary", ""), "keywords": insight.get("keywords", [])[:10],
        "entities": {k: v[:10] for k, v in (insight.get("entities") or {}).items()}, "tables": (insight.get("tables") or [])[:5],
        "words": insight.get("words", 0),
        "pages": [{"page": p["page"], "characters": p["characters"], "text": p["text"][:600]} for p in (extracted.get("pages") or [])[:3]],
    }


_CLIENT_OPTIONS = ("format", "delimiter", "header_rows", "header_row", "sheets", "kind", "use_ai")


def analyse(upload_id: str, options: dict) -> dict:
    with db.connect() as conn:
        upload = _owned(conn, upload_id)
    if upload["status"] not in ("received", "analysed"):
        raise BadRequest("The upload is not complete yet.")
    # Plans (what a model or the rules made of the top of each table) are the server's: a client cannot supply them.
    previous = (db.loads(upload["analysis"], {}) or {}).get("options", {}).get("plans", {})
    kept = {k: v for k, v in options.items() if k in _CLIENT_OPTIONS}
    found: dict = {}
    result = _analyse_file(_path(upload_id), upload["filename"], {**kept, "plans": previous, "_plans_out": found, "reinterpret": bool(options.get("reinterpret"))})
    extracted = result.pop("_extracted", None)
    if extracted is not None:
        _path(upload_id, ".extract.json").write_text(json.dumps(extracted, default=str))
    result["options"] = {**kept, "plans": found} if found else dict(kept)
    result["sha256"] = upload["sha256"]
    result["size"] = upload["size"]
    result["suggestions"] = _suggestions(upload, result)
    with db.connect() as conn:
        conn.execute("UPDATE uploads SET analysis = ?, status = 'analysed' WHERE id = ?", (db.dumps(result), upload_id))
        return public(_owned(conn, upload_id))


def _suggestions(upload: dict, result: dict) -> dict:
    """Quick hints for the wizard: the same file already stored, and datasets this could be added to."""
    stem = re.sub(r"[\d_\-\s.]+", " ", Path(upload["filename"]).stem).strip().lower()
    with db.connect() as conn:
        where, params = access.visible_sql("d")
        same = db.rows(conn, f"SELECT DISTINCT d.id, d.name FROM versions v JOIN datasets d ON d.id = v.dataset_id WHERE v.sha256 = ? AND {where}",
                       (upload["sha256"], *params))
        candidates = db.rows(conn, f"SELECT d.id, d.name, d.kind FROM datasets d WHERE d.kind = ? AND d.origin != 'view' AND {where} ORDER BY d.updated_at DESC LIMIT 200",
                             (result["kind"], *params))
    similar = [c for c in candidates if stem and stem in re.sub(r"[\d_\-\s.]+", " ", c["name"]).strip().lower()][:5]
    first = (result.get("sheets") or [{}])[0].get("interpretation") or {}
    tags: list[str] = []
    for sheet in result.get("sheets") or []:
        for tag in (sheet.get("interpretation") or {}).get("tags") or []:
            if tag not in tags:
                tags.append(tag)
    return {"identical": same, "append_targets": similar, "name": Path(upload["filename"]).stem.replace("_", " ").strip()[:80] or "Dataset",
            "description": describe_plan(first) if first else "", "tags": tags[:5]}


# --- commit ---------------------------------------------------------------------------------

def slugify(name: str, conn, keep: str = "") -> str:
    base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:48] or "dataset"
    if base[0].isdigit():
        base = "d_" + base
    slug, n = base, 2
    while conn.execute("SELECT 1 FROM datasets WHERE slug = ? AND id != ?", (slug, keep)).fetchone():
        slug, n = f"{base}_{n}", n + 1
    return slug


def table_name(slug: str, sheet: str, multiple: bool) -> str:
    if not multiple:
        return slug
    part = re.sub(r"[^a-z0-9]+", "_", sheet.lower()).strip("_")[:40] or "sheet"
    return f"{slug}__{part}"


def commit(upload_id: str, payload: dict) -> dict:
    """Store an analysed upload as a new dataset, or as a new version of one (replace or append)."""
    with _lock(upload_id):
        with db.connect() as conn:
            upload = _owned(conn, upload_id)
        if upload["status"] != "analysed":
            raise BadRequest("Analyse the upload before saving it." if upload["status"] != "committed" else "This upload was already saved.")
        analysis = db.loads(upload["analysis"], {})
        mode = payload.get("mode") or "create"
        if mode not in MODES:
            raise BadRequest("mode must be create, replace or append.")
        target = None
        if mode != "create":
            with db.connect() as conn:
                target = access.get_editable(conn, str(payload.get("dataset_id") or ""))
            if target["kind"] != analysis["kind"] or target["origin"] == "view":
                raise BadRequest(f"{target['name']} holds {target['kind']} data, so this file cannot be added to it.")
        if analysis["kind"] == formats.STRUCTURED:
            result = _commit_structured(upload, analysis, payload, mode, target)
        else:
            result = _commit_unstructured(upload, analysis, payload, mode, target)
        with db.connect() as conn:
            conn.execute("UPDATE uploads SET status = 'committed' WHERE id = ?", (upload_id,))
        for suffix in (".part", ".extract.json"):
            _path(upload_id, suffix).unlink(missing_ok=True)
    from backend import guidance, jobs

    if analysis["classification"].get("ambiguous"):
        guidance.ask_classification(result["dataset"]["id"], upload["filename"], analysis["classification"])
    jobs.submit("link", result["dataset"]["id"])
    return result


def _new_dataset(conn, payload: dict, kind: str, lakehouse_id: str, warehouse_id: str, filename: str) -> dict:
    name = str(payload.get("name") or "").strip()[:120] or Path(filename).stem
    dataset_id = db.new_id("d")
    visibility = security.check_visibility(payload.get("visibility"))
    conn.execute(
        "INSERT INTO datasets (id, name, slug, description, kind, owner, visibility, lakehouse_id, warehouse_id, tags, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (dataset_id, name, slugify(name, conn), str(payload.get("description") or "")[:2000], kind, security.new_owner(), visibility,
         lakehouse_id, warehouse_id, db.dumps([str(t)[:40] for t in (payload.get("tags") or [])][:20]), db.now(), db.now()),
    )
    return db.row(conn, "SELECT * FROM datasets WHERE id = ?", (dataset_id,))


def _store_raw(lakehouse: dict, path: Path, upload: dict, content_type: str) -> dict:
    store = connections.store_for(lakehouse)
    key = raw_key(upload["sha256"], upload["filename"])
    existing = store.head(key)
    if existing and existing.get("metadata", {}).get("sha256") == upload["sha256"]:
        return {"key": key, "uri": store.uri(key), "size": existing["size"], "sha256": upload["sha256"], "lakehouse_id": lakehouse["id"], "deduplicated": True}
    stored = store.put_file(key, path, content_type, {"sha256": upload["sha256"], "original-filename": upload["filename"][:200]})
    return {"key": stored.key, "uri": stored.uri, "size": stored.size, "sha256": stored.sha256, "etag": stored.etag,
            "version_id": stored.version_id, "lakehouse_id": lakehouse["id"], "deduplicated": False}


def _commit_structured(upload: dict, analysis: dict, payload: dict, mode: str, target: dict | None) -> dict:
    warehouse = connections.usable(str(payload.get("warehouse_id") or (target or {}).get("warehouse_id") or ""), "warehouse")
    lakehouse = connections.usable(warehouse["storage_id"] or connections.LOCAL_LAKEHOUSE, "lakehouse")
    path = _path(upload["id"])
    options = analysis.get("options") or {}
    handler = formats.get(analysis["format"])
    sheets = {sheet.name: sheet for sheet in handler.read(path, {**options, "filename": upload["filename"], "frozen": True})}
    plans = {item["name"]: item for item in analysis["sheets"]}
    for item in payload.get("sheets") or []:
        if item.get("name") in plans:
            plans[item["name"]] = {**plans[item["name"]], **{k: v for k, v in item.items() if k in ("include", "columns", "rules")}}
    chosen = [plan for plan in plans.values() if plan.get("include", True) and plan["name"] in sheets]
    if not chosen:
        raise BadRequest("Choose at least one sheet to load.")
    typed_tables, failures, validations = {}, {}, {}
    for plan in chosen:
        columns = _check_columns(plan["columns"], sheets[plan["name"]])
        typed, failed = engine.apply_types(sheets[plan["name"]].table, columns)
        typed_tables[plan["name"]] = typed
        if failed:
            failures[plan["name"]] = failed
        if plan.get("rules"):
            validations[plan["name"]] = engine.validate(typed, plan["rules"])
    if payload.get("on_validation_fail") == "reject" and any(not v["passed"] for v in validations.values()):
        bad = [f"{name}: {r['column']} {r['rule']} ({r['failures']} rows)" for name, v in validations.items() for r in v["results"] if not r["passed"]]
        raise BadRequest("Validation failed, so nothing was saved: " + "; ".join(bad[:10]))

    cat = connections.catalog_for(lakehouse)
    ns = connections.namespace_for(lakehouse)
    if not target and not str(payload.get("description") or "").strip():
        payload = {**payload, "description": _described(sheets, chosen)}
    with db.connect() as conn:
        dataset = target or _new_dataset(conn, payload, formats.STRUCTURED, lakehouse["id"], warehouse["id"], upload["filename"])
        previous = db.row(conn, "SELECT * FROM versions WHERE dataset_id = ? AND number = ?", (dataset["id"], dataset["current_version"]))
    previous_tables = {t["sheet"]: t for t in db.loads(previous["tables"], [])} if previous else {}
    multiple = len(chosen) > 1 or any(t["name"] != dataset["slug"] for t in previous_tables.values())
    tables, profiles = [], {}
    try:
        for plan in chosen:
            data = typed_tables[plan["name"]]
            name = previous_tables[plan["name"]]["name"] if plan["name"] in previous_tables else table_name(dataset["slug"], plan["name"], multiple)
            source_metadata = _source_metadata(sheets[plan["name"]], upload["filename"])
            written = iceberg.write(cat, ns, name, data, mode if plan["name"] in previous_tables else "create", _table_properties(source_metadata))
            entry = {"name": name, "sheet": plan["name"], **written, "lakehouse_id": lakehouse["id"], "source_metadata": source_metadata,
                     "previous_snapshot_id": (previous_tables.get(plan["name"]) or {}).get("snapshot_id"),
                     "columns": [{"name": f.name, "type": str(f.type)} for f in data.schema]}
            if warehouse["type"] != "local":
                entry["cdw"] = _publish(warehouse, lakehouse, name, data, mode if plan["name"] in previous_tables else "create", upload["id"])
            full = iceberg.read(cat, written["identifier"]) if mode == "append" and plan["name"] in previous_tables else data
            entry["rows"] = full.num_rows
            profiles[name] = engine.profile(full)
            tables.append(entry)
        for sheet_name, old in previous_tables.items():
            if sheet_name not in {t["sheet"] for t in tables} and mode == "append":
                tables.append(old)
        raw = _store_raw(lakehouse, path, upload, formats.get(analysis["format"]).content_type) if payload.get("keep_raw", True) else {}
    except Exception:
        if target is None:
            with db.connect() as conn:
                conn.execute("DELETE FROM datasets WHERE id = ?", (dataset["id"],))
        raise
    version = _record_version(dataset, mode, upload, analysis, tables, raw, {"status": "complete"}, profiles,
                              {"conversion_failures": failures, "rules": validations}, payload)
    audit.record("upload.commit", dataset["id"], kind="structured", mode=mode, version=version["number"], filename=upload["filename"],
                 sha256=upload["sha256"], tables=[t["name"] for t in tables], rows=sum(t.get("rows", 0) for t in tables),
                 warehouse=warehouse["id"], lakehouse=lakehouse["id"], conversion_failures=sum(sum(v.values()) for v in failures.values()))
    from backend import catalog

    return {"dataset": catalog.get_dataset(dataset["id"]), "version": version["number"], "conversion_failures": failures, "validation": validations}


def _source_metadata(sheet: formats.Sheet, filename: str) -> dict:
    """What the lines above the table said, and who read them, kept with the table."""
    plan = sheet.plan or {}
    lines = [{k: e[k] for k in ("row", "key", "value", "role") if e.get(k) not in (None, "")} for e in plan.get("metadata", [])]
    if not lines and not plan.get("summary") and not plan.get("title"):
        return {}
    return {"file": filename[:200], "properties": plan.get("properties", {}), "lines": lines[:30], "title": plan.get("title", ""), "summary": plan.get("summary", ""),
            "table_start_row": sheet.table_start + 1, "interpreted_by": plan.get("model") or plan.get("source", "")}


def _table_properties(meta: dict) -> dict:
    """Iceberg table properties from the source metadata, so engines reading the table see it too."""
    out = {f"importflow.source.{k}": str(v)[:500] for k, v in (meta.get("properties") or {}).items()}
    if meta.get("summary"):
        out["importflow.summary"] = meta["summary"][:500]
    return out


def _described(sheets: dict, chosen: list) -> str:
    """A description for a new dataset from what a model or the file's own lines said about its first table."""
    return describe_plan(sheets[chosen[0]["name"]].plan or {})


def describe_plan(plan: dict) -> str:
    if plan.get("summary"):
        return plan["summary"]
    props = plan.get("properties") or {}
    parts = [props.get("description") or props.get("title"), f"Source: {props['source']}" if props.get("source") else "",
             f"Last updated: {props['last_updated']}" if props.get("last_updated") else ""]
    return ". ".join(str(p) for p in parts if p)[:2000]


def _check_columns(columns: list[dict], sheet: formats.Sheet) -> list[dict]:
    out, names = [], set()
    for column in columns:
        if column.get("source") not in sheet.table.column_names:
            raise BadRequest("The file changed since it was analysed. Analyse it again.")
        name = infer.column_names([column.get("name") or column.get("label")], 1)[0]
        if column.get("include", True):
            if name in names:
                raise BadRequest(f"Two columns are both called {name}.")
            names.add(name)
        kind = str(column.get("type") or "VARCHAR").upper()
        if kind not in infer.TYPES:
            raise BadRequest(f"Column types are: {', '.join(infer.TYPES)}.")
        out.append({"source": column["source"], "name": name, "type": kind, "format": str(column.get("format") or "")[:40], "include": column.get("include", True)})
    if any(c["format"] and not re.fullmatch(r"[%A-Za-z0-9/\-. :]+|currency|percent", c["format"]) for c in out):
        raise BadRequest("A date format may only hold strftime codes such as %d/%m/%Y.")
    return out


def _publish(warehouse: dict, lakehouse: dict, name: str, data: pa.Table, mode: str, upload_id: str) -> dict:
    """Make the table available in Cloudera Data Warehouse too (see storage.cdw)."""
    wh = connections.warehouse_for(warehouse)
    config = db.loads(warehouse["config"], {})
    if config.get("publish_mode") == "shared_catalog":
        wh.run(wh.refresh_statements(name))
        return {"database": wh.database, "table": name, "mode": "shared_catalog"}
    if lakehouse["type"] == "local":
        raise BadRequest("A Cloudera Data Warehouse cannot read the local lakehouse. Give the warehouse connection an S3 lakehouse for storage.")
    store = connections.store_for(lakehouse)
    folder = f"staging/{name}/{upload_id}"
    with tempfile.TemporaryDirectory(dir=staging_dir()) as temp:
        file_path = Path(temp) / "part-0.parquet"
        pq.write_table(data, file_path)
        store.put_file(f"{folder}/part-0.parquet", file_path, "application/vnd.apache.parquet", {"sha256": sha256_file(file_path)})
    statements = wh.publish_statements(name, cdw.s3a(store.uri(folder)), cdw.s3a(store.uri(f"{folder}/part-0.parquet")), mode)
    wh.run(statements)
    return {"database": wh.database, "table": name, "mode": "ctas_from_parquet", "statements": len(statements)}


def _record_version(dataset, mode, upload, analysis, tables, raw, extraction, profiles, validation, payload) -> dict:
    with db.connect() as conn:
        number = (conn.execute("SELECT MAX(number) FROM versions WHERE dataset_id = ?", (dataset["id"],)).fetchone()[0] or 0) + 1
        version_id = db.new_id("v")
        conn.execute(
            "INSERT INTO versions (id, dataset_id, number, mode, created_by, created_at, filename, format, content_type, size, sha256, rows, tables, object, "
            "extraction, profile, validation, lineage) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (version_id, dataset["id"], number, mode, security.new_owner(), db.now(), upload["filename"], analysis["format"],
             formats.get(analysis["format"]).content_type, upload["size"], upload["sha256"], sum(t.get("rows", 0) for t in tables),
             db.dumps(tables), db.dumps(raw), db.dumps(extraction), db.dumps(profiles), db.dumps(validation),
             db.dumps({"upload_id": upload["id"], "classification": analysis["classification"], "options": analysis.get("options", {}),
                       "source": payload.get("source") or "upload"})),
        )
        conn.execute("UPDATE datasets SET current_version = ?, updated_at = ? WHERE id = ?", (number, db.now(), dataset["id"]))
        return db.row(conn, "SELECT * FROM versions WHERE id = ?", (version_id,))


def document_tables(rows: list[dict], pages: list[dict]) -> tuple[pa.Table, pa.Table]:
    documents = pa.Table.from_pylist(rows, schema=pa.schema([
        ("content_id", pa.string()), ("object_key", pa.string()), ("object_uri", pa.string()), ("filename", pa.string()),
        ("content_type", pa.string()), ("size", pa.int64()), ("format", pa.string()), ("title", pa.string()), ("author", pa.string()),
        ("created", pa.string()), ("modified", pa.string()), ("page_count", pa.int64()), ("language", pa.string()), ("summary", pa.string()),
        ("keywords", pa.string()), ("entities", pa.string()), ("tables_detected", pa.int64()), ("needs_ocr", pa.bool_()),
        ("extraction_status", pa.string()), ("version", pa.int64()), ("uploaded_by", pa.string()), ("uploaded_at", pa.timestamp("us")),
    ]))
    page_table = pa.Table.from_pylist(pages, schema=pa.schema([("content_id", pa.string()), ("page", pa.int64()), ("text", pa.string()), ("characters", pa.int64())]))
    return documents, page_table


def _commit_unstructured(upload: dict, analysis: dict, payload: dict, mode: str, target: dict | None) -> dict:
    import datetime as dt

    lakehouse = connections.usable(str(payload.get("lakehouse_id") or (target or {}).get("lakehouse_id") or ""), "lakehouse")
    path = _path(upload["id"])
    cached = _path(upload["id"], ".extract.json")
    extracted = json.loads(cached.read_text()) if cached.is_file() else formats.get(analysis["format"]).extract(path, {})
    handler = formats.get(analysis["format"])
    with db.connect() as conn:
        dataset = target or _new_dataset(conn, payload, formats.UNSTRUCTURED, lakehouse["id"], "", upload["filename"])
        number = (conn.execute("SELECT MAX(number) FROM versions WHERE dataset_id = ?", (dataset["id"],)).fetchone()[0] or 0) + 1
    try:
        raw = _store_raw(lakehouse, path, upload, handler.content_type)
        props, insight = extracted.get("properties") or {}, extracted.get("insight") or {}
        row = {
            "content_id": upload["sha256"], "object_key": raw["key"], "object_uri": raw["uri"], "filename": upload["filename"],
            "content_type": handler.content_type, "size": upload["size"], "format": analysis["format"], "title": str(props.get("title") or "")[:500],
            "author": str(props.get("author") or props.get("from") or "")[:300], "created": str(props.get("created") or props.get("date") or ""),
            "modified": str(props.get("modified") or ""), "page_count": int(props.get("page_count") or len(extracted.get("pages") or []) or 0),
            "language": insight.get("language", ""), "summary": insight.get("summary", ""), "keywords": json.dumps(insight.get("keywords", [])),
            "entities": json.dumps(insight.get("entities", {})), "tables_detected": len(insight.get("tables") or []),
            "needs_ocr": bool(extracted.get("needs_ocr")), "extraction_status": extracted.get("status", "complete"), "version": number,
            "uploaded_by": security.new_owner(), "uploaded_at": dt.datetime.now(dt.UTC).replace(tzinfo=None),
        }
        pages = [{"content_id": upload["sha256"], "page": p["page"], "text": p["text"], "characters": p["characters"]} for p in extracted.get("pages") or []]
        documents, page_table = document_tables([row], pages)
        cat = connections.catalog_for(lakehouse)
        ns = connections.namespace_for(lakehouse)
        table_mode = "replace" if mode == "replace" else ("append" if target else "create")
        meta = iceberg.write(cat, ns, f"{dataset['slug']}__documents", documents, table_mode)
        page_meta = iceberg.write(cat, ns, f"{dataset['slug']}__pages", page_table, table_mode)
        tables = []
        for name, written, data in ((f"{dataset['slug']}__documents", meta, documents), (f"{dataset['slug']}__pages", page_meta, page_table)):
            full = iceberg.read(cat, written["identifier"])
            tables.append({"name": name, "sheet": name.split("__")[-1], **written, "rows": full.num_rows, "lakehouse_id": lakehouse["id"],
                           "columns": [{"name": f.name, "type": str(f.type)} for f in data.schema], "metadata": True})
    except Exception:
        if target is None:
            with db.connect() as conn:
                conn.execute("DELETE FROM datasets WHERE id = ?", (dataset["id"],))
        raise
    extraction = {k: v for k, v in extracted.items() if k not in ("pages", "text")}
    version = _record_version(dataset, mode, upload, analysis, tables, raw, extraction, {}, {}, payload)
    audit.record("upload.commit", dataset["id"], kind="unstructured", mode=mode, version=version["number"], filename=upload["filename"],
                 sha256=upload["sha256"], object_key=raw["key"], lakehouse=lakehouse["id"], needs_ocr=bool(extracted.get("needs_ocr")),
                 extraction=extracted.get("status", ""))
    from backend import catalog

    return {"dataset": catalog.get_dataset(dataset["id"]), "version": version["number"], "extraction": _document_summary(extracted)}


def reimport(dataset_id: str, fmt: str) -> str:
    """Load a dataset's stored original file again as another format, as a new dataset. Returns its id."""
    from backend import catalog

    temp, _, filename = catalog.raw_object(dataset_id)
    try:
        with db.connect() as conn:
            source = db.row(conn, "SELECT * FROM datasets WHERE id = ?", (dataset_id,))
        upload = start(filename, temp.stat().st_size)
        os.replace(temp, _path(upload["id"]))
        with db.connect() as conn:
            conn.execute("UPDATE uploads SET received = size, next_chunk = 1 WHERE id = ?", (upload["id"],))
        finish(upload["id"], "", {"format": fmt})
        with db.connect() as conn:
            conn.execute("UPDATE uploads SET analysis = json_set(analysis, '$.classification.ambiguous', json('false')) WHERE id = ?", (upload["id"],))
        result = commit(upload["id"], {"name": f"{source['name']} ({formats.get(fmt).label})", "visibility": source["visibility"],
                                       "source": {"reimported_from": dataset_id, "format": fmt}})
        return result["dataset"]["id"]
    finally:
        temp.unlink(missing_ok=True)


def cancel(upload_id: str) -> None:
    with db.connect() as conn:
        _owned(conn, upload_id)
        conn.execute("DELETE FROM uploads WHERE id = ?", (upload_id,))
    for suffix in (".part", ".extract.json"):
        _path(upload_id, suffix).unlink(missing_ok=True)


def get(upload_id: str) -> dict:
    with db.connect() as conn:
        return public(_owned(conn, upload_id))


__all__ = ["start", "add_chunk", "finish", "analyse", "commit", "cancel", "get", "stage_bytes", "Forbidden"]
