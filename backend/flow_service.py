"""How ImportFlow describes itself to other Flow services, and tells a hub where it is.

`/.well-known/flow-service.json` (spec `flow-service/1`) lists what this app offers over
MCP, what it needs and the REST routes that configure it. `needs` names each model role and
storage connection, says whether it is required and set up, and where to set it up. The
document is public and holds no secrets (no addresses, model names or keys), so a hub such as
WeaveFlow, or ChartFlow and DocFlow, can discover it without a token.

With `IMPORTFLOW_HUB_URL`, `IMPORTFLOW_HUB_KEY` and `IMPORTFLOW_PUBLIC_URL` set, the app
announces its public URL to the hub once at startup. A hub can also tell this app about
the other Flow services (`PUT /api/peers`); without one the list stays empty.
"""

import json
import logging
import os
import threading
import time
import urllib.request

from backend import security
from backend.contract import SPEC as MANIFEST_SPEC
from backend.errors import BadRequest
from backend.settings import data_dir

log = logging.getLogger("importflow")

SPEC = "flow-service/1"
_TOKENS = {"create": "POST /api/auth/tokens", "list": "GET /api/auth/tokens", "revoke": "DELETE /api/auth/tokens/{id}", "audiences": ["api", "mcp"]}


ROLE_NEEDS = {
    "llm": ("llm.chat", "Language model", "Reads the top of table files to find the header row, units and a suggested description and tags. Without one, rules do this."),
    "vision": ("llm.vision", "Vision model (OCR)", "Reads scanned pages and images. Not used by a feature yet; set it up ahead of OCR."),
    "speech": ("speech.transcribe", "Speech-to-text model", "Turns voice snippets into text. Not used by a feature yet; set it up ahead of voice input."),
}
MODELS_CONFIGURE = {"read": "GET /api/ai/status", "write": "PUT /api/models", "test": "POST /api/models/test", "ui": "/#/models"}


def needs() -> list[dict]:
    """What this app depends on and whether each is set up, with where to set it up. No addresses, model names or credentials."""
    from backend import connections, models

    cfg = models.load()
    items = []
    for role, (capability, label, purpose) in ROLE_NEEDS.items():
        features = [info["label"] for info in models.FEATURES.values() if info["role"] == role]
        items.append({
            "capability": capability, "label": label, "required": False, "purpose": purpose, "features": features,
            "configured": bool(models.resolve(role, cfg)), "fallback": "Rule-based reading" if role == "llm" else "Feature unavailable",
            "configure": MODELS_CONFIGURE, "env": [f"IMPORTFLOW_{models.ROLES[role]['env']}"] + (["IMPORTFLOW_LLM_BASE_URL", "IMPORTFLOW_LLM_API_KEY"] if role == "llm" else []),
        })
    for role, capability, label, purpose, required in (
        ("lakehouse", "storage.lakehouse", "Lakehouse (Iceberg and object storage)", "Holds the tables, raw files and documents. The built-in local lakehouse is used until another is chosen.", True),
        ("warehouse", "storage.warehouse", "Data warehouse (CDW)", "Publishes tables to a Cloudera Data Warehouse and registers its tables in place.", False),
    ):
        try:
            current = connections.record(connections.default_id(role))
            configured = role == "lakehouse" or current["type"] != "local"
            kind = current["type"]
        except Exception:
            configured, kind = False, ""
        items.append({
            "capability": capability, "label": label, "required": required, "purpose": purpose, "configured": configured, "type": kind,
            "configure": {"read": f"GET /api/connections?role={role}", "write": "POST /api/connections", "ui": "/#/connections"},
        })
    return items


def manifest() -> dict:
    return {
        "spec": SPEC,
        "name": "ImportFlow",
        "kind": "importflow",
        "version": "0.1",
        "description": "Gets data into the platform: uploads CSV, spreadsheets and documents, stores tables as Iceberg and documents as objects with extracted metadata, and links related data.",
        "mcp": {"path": "/mcp", "transport": "streamable-http", "auth": ["bearer", "oauth"]},
        "provides": [
            {"capability": "data.catalog", "via": "mcp", "tools": ["list_datasets", "describe_dataset", "get_manifest"]},
            {"capability": "data.explore", "via": "mcp", "tools": ["preview_dataset", "list_query_tables", "list_relationships"]},
            {"capability": "data.query", "via": "mcp", "tools": ["query_datasets"]},
            {"capability": "data.ingest", "via": "mcp", "tools": ["upload_file"]},
            {"capability": "documents.read", "via": "mcp", "tools": ["list_documents", "get_document_text"]},
            {"capability": "data.manifest", "via": "rest", "routes": ["GET /api/contract/manifest"], "spec": MANIFEST_SPEC},
        ],
        "consumes": [
            {"capability": "registry.peers", "configure": {"read": "GET /api/peers", "write": "PUT /api/peers"}},
        ],
        "needs": needs(),
        "tokens": _TOKENS,
        "resources": [
            {"kind": "dataset", "label": "Datasets", "list": "GET /api/datasets", "key": "datasets"},
        ],
        "constraints": {},
        "ui": {"home": "/", "upload": "/#/upload", "inbox": "/#/inbox", "mcp": "/#/agents", "access": "/#/access", "resources": {"dataset": "/#/datasets/{id}"}},
        "auth": security.enabled(),
    }


def announce() -> None:
    hub, key, url = security.env("HUB_URL").rstrip("/"), security.env("HUB_KEY"), security.env("PUBLIC_URL").rstrip("/")
    if not (hub and key and url):
        return

    def send() -> None:
        body = json.dumps({"url": url, "name": "ImportFlow"}).encode()
        request = urllib.request.Request(f"{hub}/api/announce", data=body, method="POST",
                                         headers={"Content-Type": "application/json", "X-Announce-Key": key})
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                log.info("Announced %s to the hub at %s: %s", url, hub, reply.status)
        except Exception as exc:
            log.warning("Could not announce to the hub at %s: %s", hub, exc)

    threading.Thread(target=send, name="hub-announce", daemon=True).start()


PEER_FIELDS = ("name", "kind", "url", "mcp_url", "description", "status")
MAX_PEERS = 200


def _peers_path():
    return data_dir() / "peers.json"


def peers() -> dict:
    try:
        stored = json.loads(_peers_path().read_text())
    except (FileNotFoundError, ValueError):
        stored = {}
    return {"registry": stored.get("registry"), "peers": stored.get("peers") or [], "updated_at": stored.get("updated_at")}


def set_peers(payload: dict) -> dict:
    items = payload.get("peers") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise BadRequest('Send {"peers": [{"name", "kind", "url", "mcp_url", "description", "provides", "status"}, ...]}.')
    if len(items) > MAX_PEERS:
        raise BadRequest(f"At most {MAX_PEERS} peers.")
    clean = []
    for item in items:
        if not isinstance(item, dict) or not str(item.get("url") or "").startswith(("http://", "https://")):
            continue
        entry = {key: str(item.get(key) or "").strip()[:500] for key in PEER_FIELDS}
        entry["provides"] = [str(cap)[:60] for cap in item.get("provides") or [] if isinstance(cap, str)][:20]
        clean.append(entry)
    registry = payload.get("registry")
    registry = {"name": str(registry.get("name") or "")[:80], "url": str(registry.get("url") or "")[:500]} if isinstance(registry, dict) else None
    record = {"registry": registry, "peers": clean, "updated_at": int(time.time() * 1000)}
    path = _peers_path()
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(record, indent=2))
    os.replace(temp, path)
    return record
