"""The contract other Flow services (ChartFlow, DocFlow) use to find and read ImportFlow data.

`importflow.manifest/v1` lists each dataset with where its data lives:

- structured tables: the Iceberg identifier, table location and metadata location, the
  snapshot, columns and row count, the lakehouse connection, and the CDW table when one
  was published. A consumer reads them through ImportFlow (REST `POST /api/query`, MCP
  `query_datasets`), straight from Iceberg (any engine with access to the lakehouse), or
  from CDW.
- documents (unstructured): the raw object (URI, content type, SHA-256) and the two
  metadata tables (`<slug>__documents`, `<slug>__pages`) with the extracted text.

Over the API and MCP the manifest is filtered to what the caller may see. After each upload
a copy of the manifest for every dataset in a lakehouse is also written into that lakehouse
at `_importflow/manifest.json`, for consumers that share storage rather than call the API.
"""

import json
import tempfile
from pathlib import Path

from backend import catalog, connections, db
from backend.settings import staging_dir

SPEC = "importflow.manifest/v1"
MANIFEST_KEY = "_importflow/manifest.json"


def _lakehouse_root(lakehouse_id: str) -> dict:
    if not lakehouse_id:
        return {}
    try:
        record = connections.record(lakehouse_id)
        return {"id": record["id"], "name": record["name"], "type": record["type"], "root": connections.store_for(record).uri("")}
    except Exception:
        return {"id": lakehouse_id}


def entry(dataset: dict) -> dict:
    tables = [{
        "name": t["name"], "sheet": t.get("sheet", ""), "format": "iceberg" if t.get("identifier") and not dataset.get("registered") else "",
        "iceberg": {"identifier": t.get("identifier", ""), "location": t.get("location", ""), "metadata_location": t.get("metadata_location", "")},
        "rows": t.get("rows", 0), "columns": t.get("columns", []), "cdw": t.get("cdw"), "role": "metadata" if t.get("metadata") else "data", "source_metadata": t.get("source_metadata") or {},
    } for t in dataset["tables"]]
    out = {
        "id": dataset["id"], "slug": dataset["slug"], "name": dataset["name"], "description": dataset["description"], "kind": dataset["kind"],
        "origin": dataset["origin"], "owner": dataset["owner"], "visibility": dataset["visibility"], "version": dataset["current_version"],
        "updated_at": dataset["updated_at"], "tags": dataset["tags"], "lakehouse": _lakehouse_root(dataset["lakehouse_id"]),
        "warehouse_id": dataset["warehouse_id"], "tables": tables,
        "api": {"describe": f"GET /api/datasets/{dataset['id']}", "preview": f"GET /api/datasets/{dataset['id']}/preview",
                "download": f"GET /api/datasets/{dataset['id']}/download?format=parquet", "query": "POST /api/query",
                "relationships": f"GET /api/datasets/{dataset['id']}/relationships"},
    }
    if dataset["kind"] == "unstructured" and dataset.get("document"):
        obj = dataset["document"]["object"]
        out["document"] = {"object_uri": obj.get("uri", ""), "object_key": obj.get("key", ""), "sha256": obj.get("sha256", ""),
                           "content_type": "", "needs_ocr": dataset["document"]["needs_ocr"], "properties": dataset["document"]["properties"],
                           "text": f"GET /api/datasets/{dataset['id']}/text", "raw": f"GET /api/datasets/{dataset['id']}/raw"}
    return out


def manifest() -> dict:
    datasets = catalog.list_datasets()
    return {"spec": SPEC, "generated_at": db.now(), "datasets": [entry(d) for d in datasets],
            "auth": {"header": "Authorization: Bearer <token>", "audiences": ["api", "mcp"], "tokens": "POST /api/auth/tokens"},
            "query": {"rest": "POST /api/query {sql, max_rows}", "mcp": "query_datasets", "dialect": "duckdb"}}


def publish(lakehouse_id: str) -> None:
    """Write the manifest of every dataset kept in a lakehouse into that lakehouse (runs as the system)."""
    record = connections.record(lakehouse_id)
    with db.connect() as conn:
        ids = [r["id"] for r in db.rows(conn, "SELECT id FROM datasets WHERE lakehouse_id = ?", (lakehouse_id,))]
    items = []
    for dataset_id in ids:
        try:
            items.append(entry(catalog.get_dataset(dataset_id)))
        except Exception:
            continue
    body = {"spec": SPEC, "generated_at": db.now(), "lakehouse": lakehouse_id, "datasets": items}
    with tempfile.TemporaryDirectory(dir=staging_dir()) as temp:
        path = Path(temp) / "manifest.json"
        path.write_text(json.dumps(body, indent=1, default=str))
        connections.store_for(record).put_file(MANIFEST_KEY, path, "application/json", {})
