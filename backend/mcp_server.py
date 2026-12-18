"""MCP tools for agents: find, read, query and upload data, and act on guidance.

The tools call the same functions as the REST API and run as the signed-in user (a token
with the `mcp` audience), so an agent sees exactly what that user may see. Connection tools
need an admin. The endpoint is mounted at /mcp on the FastAPI application (Streamable
HTTP), on the same port as the UI.
"""

import base64
import binascii
import json
import os

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from backend import catalog, connections, contract, flow_service, grouping, guidance, ingest, linkage, query, security
from backend.errors import BadRequest, Forbidden, NotFound
from backend.settings import env, env_int

mcp = MCPServer(
    "ImportFlow",
    instructions=(
        "ImportFlow holds the datasets people uploaded: tables (from CSV and spreadsheets, stored as Iceberg) and documents "
        "(PDFs and other files, with extracted text and metadata). Call list_datasets or get_manifest to see what exists, "
        "describe_dataset for columns, links and versions, preview_dataset for rows, and query_datasets to run one read-only "
        "SELECT (DuckDB SQL) over the tables named by list_query_tables. For documents use get_document_text. "
        "list_relationships shows how datasets link (join keys, duplicates, mentions). upload_file adds a small file. "
        "list_guidance shows open questions about how new data relates to existing data; answer_guidance answers one."
    ),
)


def transport_security() -> TransportSecuritySettings:
    """Allow loopback, plus hosts in IMPORTFLOW_MCP_ALLOWED_HOSTS and the CAI master (CDSW_MASTER_IP).

    On Cloudera AI the public application hostname is assigned at deploy time and the process
    only binds to loopback, so host checking is off there unless allowed hosts are set.
    """
    extra = [h.strip() for h in env("MCP_ALLOWED_HOSTS").split(",") if h.strip()]
    if os.environ.get("CDSW_APP_PORT", "").strip() and not extra:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    hosts = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"]
    origins = ["http://127.0.0.1", "http://127.0.0.1:*", "http://localhost", "http://localhost:*", "http://[::1]", "http://[::1]:*"]
    for item in extra:
        hosts.append(item)
        if ":" not in item:
            hosts.append(f"{item}:*")
        origins.extend([f"http://{item}", f"https://{item}", f"http://{item}:*", f"https://{item}:*"])
    master = os.environ.get("CDSW_MASTER_IP", "").strip()
    if master:
        hosts.extend([master, f"{master}:*"])
        origins.extend([f"http://{master}", f"http://{master}:*", f"https://{master}", f"https://{master}:*"])
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins)


def _guard(func) -> str:
    try:
        return json.dumps(func(), ensure_ascii=False, default=str)
    except (BadRequest, Forbidden, NotFound) as exc:
        raise ToolError(str(exc)) from exc


def _admin() -> None:
    if not security.is_admin():
        raise Forbidden("Only an admin can manage connections.")


def _brief(dataset: dict) -> dict:
    return {k: dataset[k] for k in ("id", "slug", "name", "kind", "description", "owner", "visibility", "current_version", "rows", "format", "updated_at")} | {
        "tables": [t["name"] for t in dataset["tables"]], "links": dataset.get("links", 0)}


@mcp.tool()
def list_datasets(kind: str = "", search: str = "") -> str:
    """Datasets you can see. kind: structured (tables), unstructured (documents) or empty for both. search matches names and descriptions."""
    return _guard(lambda: {"datasets": [_brief(d) for d in catalog.list_datasets(kind, search)]})


@mcp.tool()
def describe_dataset(dataset: str) -> str:
    """A dataset's tables and columns, versions, profile, validation results, document metadata and its links to other datasets.

    dataset: id or slug."""
    def run():
        found = catalog.get_dataset(dataset)
        found["relationships"] = linkage.list_relationships(found["id"])[:30]
        return found
    return _guard(run)


@mcp.tool()
def preview_dataset(dataset: str, table: str = "", rows: int = 20) -> str:
    """The first rows of one of a dataset's tables (the first table when table is empty)."""
    return _guard(lambda: catalog.preview(dataset, table, rows))


@mcp.tool()
def list_query_tables() -> str:
    """The table names query_datasets can read, with their dataset and columns."""
    return _guard(lambda: {"tables": query.tables_for_caller(), "dialect": "duckdb"})


@mcp.tool()
def query_datasets(sql: str, max_rows: int = 100) -> str:
    """Run one read-only SELECT (DuckDB SQL) over the tables from list_query_tables. A row limit is added automatically."""
    return _guard(lambda: query.run(sql, max(1, min(int(max_rows), 5000))))


@mcp.tool()
def list_documents(search: str = "") -> str:
    """Document datasets (PDFs and other unstructured files) with their extracted properties, language, summary and OCR status."""
    def run():
        out = []
        for d in catalog.list_datasets("unstructured", search):
            doc = d.get("document") or {}
            insight = doc.get("insight") or {}
            out.append({**_brief(d), "properties": doc.get("properties", {}), "needs_ocr": doc.get("needs_ocr", False),
                        "language": insight.get("language", ""), "summary": insight.get("summary", ""), "object_uri": (doc.get("object") or {}).get("uri", "")})
        return {"documents": out}
    return _guard(run)


@mcp.tool()
def get_document_text(dataset: str, content_id: str = "") -> str:
    """The text of each page of a document dataset. content_id (a SHA-256) picks one file when the dataset holds several."""
    return _guard(lambda: catalog.document_text(dataset, content_id))


@mcp.tool()
def upload_file(filename: str, content_base64: str = "", text: str = "", name: str = "", mode: str = "create", dataset: str = "",
                visibility: str = "") -> str:
    """Upload a small file (up to IMPORTFLOW_MCP_UPLOAD_MB, 10 MB by default) and save it with the detected settings.

    Pass the bytes as content_base64, or plain text (CSV, JSON lines, text) as text. mode: create (a new dataset), replace or
    append (to dataset). Linking with other datasets runs afterwards; see list_guidance for questions it raises."""
    def run():
        if bool(content_base64) == bool(text):
            raise BadRequest("Pass either content_base64 or text.")
        try:
            data = base64.b64decode(content_base64, validate=True) if content_base64 else text.encode()
        except (binascii.Error, ValueError):
            raise BadRequest("content_base64 is not valid base64.") from None
        limit = env_int("MCP_UPLOAD_MB", 10, 1, 100) * 1024 * 1024
        if len(data) > limit:
            raise BadRequest(f"Files sent over MCP must be {limit // (1024 * 1024)} MB or smaller; use the REST API or the web app for larger ones.")
        upload = ingest.stage_bytes(filename, data)
        result = ingest.commit(upload["id"], {"name": name or upload["analysis"]["suggestions"]["name"], "mode": mode, "dataset_id": dataset,
                                              "visibility": visibility, "source": "mcp"})
        return {"dataset": _brief(result["dataset"]), "version": result["version"], "classification": upload["analysis"]["classification"],
                "conversion_failures": result.get("conversion_failures", {}), "extraction": result.get("extraction")}
    return _guard(run)


@mcp.tool()
def list_relationships(dataset: str = "", min_confidence: float = 0.0) -> str:
    """Links between datasets you can see: joinable columns, foreign keys, duplicates, versions, similar data and documents that mention table values, each with confidence and evidence."""
    return _guard(lambda: {"relationships": linkage.list_relationships(dataset, min_confidence=min_confidence)})


@mcp.tool()
def list_collections() -> str:
    """Groups of related datasets (proposed or accepted) and the merge actions proposed or applied for them."""
    return _guard(lambda: {"collections": grouping.list_collections(), "actions": grouping.list_actions()})


@mcp.tool()
def list_guidance(status: str = "open") -> str:
    """Questions ImportFlow is asking about how data relates (open, answered or all), each with evidence, options with confidence and a recommendation."""
    return _guard(lambda: {"guidance": guidance.list_guidance(status)})


@mcp.tool()
def answer_guidance(guidance_id: str, option: str, reason: str = "", remember: bool = True) -> str:
    """Answer a guidance request with one of its option ids ("keep_standalone" always works). remember=true applies the same answer to similar cases later."""
    return _guard(lambda: guidance.answer(guidance_id, option, reason, remember))


@mcp.tool()
def get_manifest() -> str:
    """The importflow.manifest/v1 document: every dataset you can see with its Iceberg tables, object locations and API routes."""
    return _guard(contract.manifest)


@mcp.tool()
def list_connections() -> str:
    """Admin: lakehouse and warehouse connections. Secrets are never shown, only whether each is set."""
    def run():
        _admin()
        return {"connections": connections.list_connections(), "presets": list(connections.presets()["s3"])}
    return _guard(run)


@mcp.tool()
def save_connection(connection: str = "", name: str = "", role: str = "", type: str = "", config_json: str = "{}", secrets_json: str = "{}",
                    storage_id: str = "", disabled: bool | None = None, is_default: bool = False) -> str:
    """Admin: create a connection (no connection id) or change one (rotate secrets by passing new ones, disable, rename, set default).

    role: lakehouse or warehouse. type: s3, adls, gcs, local (lakehouse) or impala, hive (warehouse). config_json and secrets_json
    are JSON objects; see GET /api/connections/presets for fields. Secrets are encrypted at rest and never returned."""
    def run():
        _admin()
        try:
            config, secrets = json.loads(config_json or "{}"), json.loads(secrets_json or "{}")
        except ValueError:
            raise BadRequest("config_json and secrets_json must be JSON objects.") from None
        if connection:
            payload = {k: v for k, v in {"name": name or None, "config": config or None, "secrets": secrets or None, "storage_id": storage_id or None,
                                         "disabled": disabled, "is_default": is_default or None}.items() if v is not None}
            return connections.update(connection, payload)
        return connections.create({"name": name, "role": role, "type": type, "config": config, "secrets": secrets, "storage_id": storage_id,
                                   "is_default": is_default})
    return _guard(run)


@mcp.tool()
def test_connection(connection: str, write: bool = True) -> str:
    """Admin: check a connection step by step (reach, sign in, list, write and delete a probe object) and say what failed."""
    def run():
        _admin()
        return connections.test(connection, write)
    return _guard(run)


@mcp.tool()
def remove_connection(connection: str) -> str:
    """Admin: remove a connection that no dataset uses (disable it instead to keep its datasets readable)."""
    def run():
        _admin()
        connections.delete(connection)
        return {"removed": connection}
    return _guard(run)


@mcp.tool()
def list_peers() -> dict:
    """Other Flow services in this workspace (such as ChartFlow and DocFlow), what each offers and its MCP URL."""
    return flow_service.peers()
