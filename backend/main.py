"""FastAPI application: JSON API, React UI, and the MCP endpoint, all on 127.0.0.1:CDSW_APP_PORT."""

import json
import logging
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.background import BackgroundTask
from starlette.middleware.gzip import GZipMiddleware

from backend import (
    accesslog, audit, catalog, connections, contract, engine, flow_service, formats, grouping, guidance, infer, ingest, jobs, linkage, llm, models,
    query, secret_store, security, sources,
)
from backend.errors import BadRequest, Forbidden, NotFound
from backend.mcp_server import mcp, transport_security
from backend.security import oauth, routes as auth_routes
from backend.security.middleware import PUBLIC_API, SecurityMiddleware
from backend.settings import ROOT, auto_apply_at, chunk_bytes, link_confident_at, link_review_below, max_upload_bytes

DIST = ROOT / "frontend" / "dist"
log = logging.getLogger("importflow")

accesslog.install()

mcp_app = mcp.streamable_http_app(
    streamable_http_path="/mcp", json_response=True, stateless_http=True, transport_security=transport_security(), host="127.0.0.1",
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _call_quietly(security.bootstrap)
    _call_quietly(_secret_warning)
    _call_quietly(connections.ensure_builtins)
    _call_quietly(ingest.purge_expired)
    _call_quietly(flow_service.announce)
    threading.Thread(target=_warm, name="warm", daemon=True).start()
    async with mcp.session_manager.run():
        yield


def _warm() -> None:
    """Pay the one-off start-up costs (library imports, catalog set-up) before the first person opens a page."""
    try:
        import pyarrow.fs  # noqa: F401
        import pyiceberg.table  # noqa: F401

        engine.connect([]).close()
        for lakehouse in connections.list_connections("lakehouse"):
            try:
                connections.catalog_for(connections.record(lakehouse["id"]))
            except Exception:
                continue
    except Exception:
        return


API_DESCRIPTION = """REST API for ImportFlow: uploads, the dataset catalog, read-only queries, links, guidance, collections and connections.

**Signed in to ImportFlow in this browser?** Then everything on this page works with your own session, including writes.

**External clients (scripts, ChartFlow, DocFlow) use an API token.** Press **Authorize** and paste the token (without the word
Bearer). Make one on the app's **Access** page (audience `api`), or `POST /api/auth/tokens`. From curl:

    curl -H "Authorization: Bearer $TOKEN" $APP_URL/api/datasets
    curl -H "Authorization: Bearer $TOKEN" -F file=@sales.csv -F name=Sales $APP_URL/api/datasets/import

The data contract for other services is `GET /api/contract/manifest` (spec `importflow.manifest/v1`)."""

app = FastAPI(title="ImportFlow", description=API_DESCRIPTION, lifespan=lifespan, redirect_slashes=False, docs_url=None,
              swagger_ui_parameters={"persistAuthorization": True})

_CSRF_FOR_DOCS = """
    window.__csrf = "";
    fetch("api/auth/session", {credentials: "same-origin"}).then((r) => r.json()).then((s) => { window.__csrf = s.csrf || ""; }).catch(() => {});
    const ui = SwaggerUIBundle({
        requestInterceptor: (req) => {
            if (window.__csrf && !/^(GET|HEAD|OPTIONS)$/i.test(req.method) && !req.headers["X-CSRF-Token"]) {
                req.headers["X-CSRF-Token"] = window.__csrf;
            }
            return req;
        },"""

# /docs runs with the signed-in user's session, so Swagger UI is pinned to one release and checked with
# Subresource Integrity: a changed file on the CDN is refused by the browser instead of run.
SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0"
SWAGGER_JS = (f"{SWAGGER_UI}/swagger-ui-bundle.js", "sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+")
SWAGGER_CSS = (f"{SWAGGER_UI}/swagger-ui.css", "sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc")


@app.get("/docs", include_in_schema=False)
def docs() -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    page = get_swagger_ui_html(
        openapi_url="openapi.json", title="ImportFlow API", swagger_js_url=SWAGGER_JS[0], swagger_css_url=SWAGGER_CSS[0],
        swagger_favicon_url="favicon.svg", swagger_ui_parameters={**app.swagger_ui_parameters, "validatorUrl": None},
    ).body.decode()
    page = page.replace("    const ui = SwaggerUIBundle({", _CSRF_FOR_DOCS, 1)
    page = page.replace(f'<script src="{SWAGGER_JS[0]}"></script>',
                        f'<script src="{SWAGGER_JS[0]}" integrity="{SWAGGER_JS[1]}" crossorigin="anonymous" nonce="{nonce}"></script>')
    page = page.replace(f'<link type="text/css" rel="stylesheet" href="{SWAGGER_CSS[0]}">',
                        f'<link type="text/css" rel="stylesheet" href="{SWAGGER_CSS[0]}" integrity="{SWAGGER_CSS[1]}" crossorigin="anonymous">')
    page = page.replace("<script>", f'<script nonce="{nonce}">')
    policy = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src https://cdn.jsdelivr.net 'unsafe-inline'; "
              "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
    return HTMLResponse(page, headers={"Content-Security-Policy": policy, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"})


def _openapi() -> dict:
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title=app.title, version="1.0.0", description=app.description, routes=app.routes)
    schema.setdefault("components", {})["securitySchemes"] = {
        "BearerToken": {"type": "http", "scheme": "bearer", "description": "An API token (audience `api`). Paste the token only."}}
    for path, item in schema.get("paths", {}).items():
        if not path.startswith("/api/") or path in PUBLIC_API:
            continue
        for method, operation in item.items():
            if method in ("get", "post", "put", "patch", "delete"):
                operation["security"] = [{"BearerToken": []}]
                operation.setdefault("responses", {}).setdefault("401", {"description": "Missing, expired or revoked token."})
    app.openapi_schema = schema
    return schema


BODY_SLACK = 1024 * 1024
JSON_LIMIT = 16 * 1024 * 1024  # chunks, MCP uploads (base64) and JSON bodies
_WHOLE_FILE_PATHS = ("/api/uploads/file", "/api/datasets/import")


class _BodyTooLarge(HTTPException):
    def __init__(self, limit: int):
        super().__init__(status_code=413, detail=f"The request is larger than {limit // (1024 * 1024)} MB. Large files are sent in chunks (IMPORTFLOW_MAX_UPLOAD_MB).")


class BodyLimitMiddleware:
    """Refuses request bodies over the limit while they arrive: whole-file uploads may be up to IMPORTFLOW_MAX_UPLOAD_MB,
    every other request (including each chunk) up to max(chunk size, 16 MB)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = max_upload_bytes() if scope.get("path") in _WHOLE_FILE_PATHS else max(chunk_bytes(), JSON_LIMIT)
        declared = dict(scope.get("headers") or []).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit + BODY_SLACK:
            return await self._refuse(scope, receive, send, limit)
        received, started = 0, False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit + BODY_SLACK:
                    raise _BodyTooLarge(limit)
            return message

        async def tracked_send(message):
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLarge:
            if started:
                raise
            await self._refuse(scope, receive, send, limit)

    @staticmethod
    async def _refuse(scope, receive, send, limit: int) -> None:
        await JSONResponse({"detail": _BodyTooLarge(limit).detail}, status_code=413, headers={"Connection": "close"})(scope, receive, send)


UI_POLICY = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; "
             "font-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class SecurityHeadersMiddleware:
    """nosniff, no referrer and no framing on every response; a strict CSP on the UI (the /docs page sets its own)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")

        async def wrapped(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                names = {k.lower() for k, _ in headers}
                extra = [(b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"), (b"x-frame-options", b"DENY")]
                if path != "/docs" and not path.startswith(("/api/", "/mcp", "/oauth/")):
                    extra.append((b"content-security-policy", UI_POLICY.encode()))
                if message.get("status") == 200 and (path.startswith("/assets/") or path == "/" or path == "/index.html"):
                    extra.append((b"cache-control", b"public, max-age=31536000, immutable" if path.startswith("/assets/") else b"no-cache"))
                headers += [(k, v) for k, v in extra if k not in names]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, wrapped)


class SelectiveGZip:
    """gzip for the UI bundle and JSON API replies; not the MCP and OAuth endpoints and not file downloads."""

    SKIP = ("/mcp", "/oauth/", "/.well-known/")

    def __init__(self, app):
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1024, compresslevel=5)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if not path or path.startswith(self.SKIP) or path.endswith(("/raw", "/download", "/export")) or "/export." in path:
            return await self.app(scope, receive, send)
        return await self.gzip(scope, receive, send)


app.openapi = _openapi
for route in mcp_app.routes:
    app.router.routes.insert(0, route)
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(SecurityMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(SelectiveGZip)
app.include_router(auth_routes.router)
app.include_router(oauth.router)


def _call_quietly(func) -> None:
    try:
        func()
    except Exception:
        log.exception("Startup task failed")


def _secret_warning() -> None:
    warning = secret_store.startup_warning()
    if warning:
        log.warning(warning)


def _call(func):
    try:
        return func()
    except BadRequest as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Forbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


# --- service --------------------------------------------------------------------------------

@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "app": "ImportFlow", "mcp_path": "/mcp"}


@app.get("/.well-known/flow-service.json", include_in_schema=False)
def flow_service_manifest() -> dict:
    return flow_service.manifest()


@app.get("/api/peers")
def get_peers() -> dict:
    return flow_service.peers()


@app.put("/api/peers")
def put_peers(payload: dict) -> dict:
    return _call(lambda: flow_service.set_peers(payload))


@app.get("/api/meta")
def meta() -> dict:
    """Limits, supported formats and thresholds the UI shows."""
    return {
        "max_upload_bytes": max_upload_bytes(), "chunk_bytes": chunk_bytes(), "extensions": formats.supported_extensions(),
        "formats": [{"name": h.name, "label": h.label, "kind": h.kind, "extensions": list(h.extensions)} for h in formats.handlers()],
        "types": list(infer.TYPES), "rules": list(engine.RULES),
        "link_review_below": link_review_below(), "link_confident_at": link_confident_at(), "auto_apply_at": auto_apply_at(),
        "mcp_path": "/mcp", "manifest_spec": contract.SPEC,
    }


@app.get("/api/agent")
def agent() -> dict:
    tools = []
    for tool in mcp._tool_manager.list_tools() if hasattr(mcp, "_tool_manager") else []:
        tools.append({"name": tool.name, "description": (tool.description or "").split("\n")[0]})
    return {"mcp_path": "/mcp", "transport": "streamable-http", "tools": tools}


# --- uploads --------------------------------------------------------------------------------

@app.post("/api/uploads", status_code=201)
def upload_start(payload: dict) -> dict:
    return _call(lambda: ingest.start(str(payload.get("filename") or ""), payload.get("size") or 0))


@app.put("/api/uploads/{upload_id}/chunks/{index}")
async def upload_chunk(upload_id: str, index: int, request: Request) -> dict:
    data = await request.body()
    return await run_in_threadpool(lambda: _call(lambda: ingest.add_chunk(upload_id, index, data)))


@app.post("/api/uploads/{upload_id}/complete")
def upload_complete(upload_id: str, payload: dict | None = None) -> dict:
    payload = payload or {}
    return _call(lambda: ingest.finish(upload_id, str(payload.get("sha256") or ""), payload.get("options") or {}))


@app.post("/api/uploads/{upload_id}/analyse")
def upload_analyse(upload_id: str, payload: dict | None = None) -> dict:
    return _call(lambda: ingest.analyse(upload_id, (payload or {}).get("options") or {}))


@app.post("/api/uploads/{upload_id}/commit")
def upload_commit(upload_id: str, payload: dict) -> dict:
    return _call(lambda: ingest.commit(upload_id, payload))


@app.get("/api/uploads/{upload_id}")
def upload_get(upload_id: str) -> dict:
    return _call(lambda: ingest.get(upload_id))


@app.delete("/api/uploads/{upload_id}", status_code=204)
def upload_cancel(upload_id: str) -> None:
    _call(lambda: ingest.cancel(upload_id))


def _options(text: str) -> dict:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="options must be a JSON object.") from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="options must be a JSON object.")
    return value


@app.post("/api/uploads/file", status_code=201)
def upload_file(file: UploadFile = File(...), options: str = Form(default="{}")) -> dict:
    """Send a whole file in one request; returns the analysed upload to review and commit."""
    return _call(lambda: ingest.stage_stream(file.filename or "upload", file.size or 0, file.file, _options(options)))


@app.post("/api/datasets/import", status_code=201)
def import_file(file: UploadFile = File(...), name: str = Form(default=""), mode: str = Form(default="create"), dataset_id: str = Form(default=""),
                visibility: str = Form(default=""), description: str = Form(default=""), options: str = Form(default="{}"),
                warehouse_id: str = Form(default=""), lakehouse_id: str = Form(default="")) -> dict:
    """Upload and save in one call, with the detected settings (for scripts and services)."""
    def run():
        upload = ingest.stage_stream(file.filename or "upload", file.size or 0, file.file, _options(options))
        return ingest.commit(upload["id"], {"name": name or upload["analysis"]["suggestions"]["name"], "mode": mode, "dataset_id": dataset_id,
                                            "visibility": visibility, "description": description, "warehouse_id": warehouse_id,
                                            "lakehouse_id": lakehouse_id, "source": "api"})
    return _call(run)


# --- datasets -------------------------------------------------------------------------------

@app.get("/api/datasets")
def datasets_list(kind: str = "", search: str = "") -> dict:
    return {"datasets": catalog.list_datasets(kind, search)}


@app.get("/api/datasets/{dataset_id}")
def dataset_get(dataset_id: str) -> dict:
    return _call(lambda: catalog.get_dataset(dataset_id))


@app.patch("/api/datasets/{dataset_id}")
def dataset_update(dataset_id: str, payload: dict) -> dict:
    return _call(lambda: catalog.update_dataset(dataset_id, payload))


@app.delete("/api/datasets/{dataset_id}", status_code=204)
def dataset_delete(dataset_id: str, purge: bool = False) -> None:
    _call(lambda: catalog.delete_dataset(dataset_id, purge))


@app.put("/api/datasets/{dataset_id}/shares")
def dataset_share(dataset_id: str, payload: dict) -> dict:
    return _call(lambda: catalog.set_share(dataset_id, str(payload.get("username") or ""), str(payload.get("role") or "")))


@app.get("/api/datasets/{dataset_id}/preview")
def dataset_preview(dataset_id: str, table: str = "", rows: int = 50) -> dict:
    return _call(lambda: catalog.preview(dataset_id, table, rows))


@app.get("/api/datasets/{dataset_id}/profile")
def dataset_profile(dataset_id: str, table: str = "") -> dict:
    return _call(lambda: catalog.profile(dataset_id, table))


@app.get("/api/datasets/{dataset_id}/download")
def dataset_download(dataset_id: str, table: str = "", format: str = "csv") -> Response:
    body, media, name = _call(lambda: catalog.download(dataset_id, table, format))
    return Response(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/datasets/{dataset_id}/raw")
def dataset_raw(dataset_id: str, version: int = 0) -> FileResponse:
    path, media, name = _call(lambda: catalog.raw_object(dataset_id, version))
    # Served as an attachment with nosniff, so a stored HTML or SVG file is never rendered in the app's origin.
    return FileResponse(path, media_type="application/octet-stream" if media.startswith(("text/html", "image/svg")) else media, filename=name,
                        content_disposition_type="attachment", background=BackgroundTask(lambda: Path(path).unlink(missing_ok=True)))


@app.get("/api/datasets/{dataset_id}/text")
def dataset_text(dataset_id: str, content_id: str = "") -> dict:
    return _call(lambda: catalog.document_text(dataset_id, content_id))


@app.get("/api/datasets/{dataset_id}/relationships")
def dataset_relationships(dataset_id: str) -> dict:
    return _call(lambda: {"relationships": linkage.list_relationships(dataset_id)})


@app.post("/api/datasets/{dataset_id}/relink")
def dataset_relink(dataset_id: str) -> dict:
    def run():
        found = catalog.get_dataset(dataset_id)
        if not found["can_edit"]:
            raise Forbidden("Only the owner, an editor or an admin can run matching again.")
        return {"job": jobs.submit("link", found["id"])}
    return _call(run)


@app.get("/api/datasets/{dataset_id}/jobs")
def dataset_jobs(dataset_id: str) -> dict:
    return _call(lambda: {"jobs": jobs.status(catalog.get_dataset(dataset_id)["id"])})


# --- query, links, guidance, collections ----------------------------------------------------

@app.post("/api/query")
def run_query(payload: dict) -> dict:
    return _call(lambda: query.run(str(payload.get("sql") or ""), payload.get("max_rows")))


@app.get("/api/query/tables")
def query_tables() -> dict:
    return {"tables": query.tables_for_caller(), "dialect": "duckdb"}


@app.get("/api/query/values")
def query_values(table: str, column: str, limit: int = 20) -> dict:
    return _call(lambda: query.column_values(table, column, limit))


@app.post("/api/query/builder")
def query_builder(payload: dict) -> dict:
    return _call(lambda: query.build(payload))


@app.get("/api/relationships")
def relationships(min_confidence: float = 0.0, include_rejected: bool = False) -> dict:
    return {"relationships": linkage.list_relationships("", include_rejected, min_confidence)}


@app.get("/api/graph")
def graph() -> dict:
    return linkage.graph()


@app.patch("/api/relationships/{relationship_id}")
def relationship_decide(relationship_id: str, payload: dict) -> dict:
    return _call(lambda: linkage.decide(relationship_id, str(payload.get("status") or ""), str(payload.get("reason") or "")))


@app.get("/api/guidance")
def guidance_list(status: str = "open", dataset_id: str = "") -> dict:
    return {"guidance": guidance.list_guidance(status, dataset_id)}


@app.get("/api/guidance/count")
def guidance_count() -> dict:
    return {"open": guidance.open_count()}


@app.get("/api/guidance/{guidance_id}")
def guidance_get(guidance_id: str) -> dict:
    return _call(lambda: guidance.get(guidance_id))


@app.post("/api/guidance/{guidance_id}/answer")
def guidance_answer(guidance_id: str, payload: dict) -> dict:
    return _call(lambda: guidance.answer(guidance_id, str(payload.get("option") or ""), str(payload.get("reason") or ""),
                                         bool(payload.get("remember", True))))


@app.post("/api/guidance/{guidance_id}/revisit")
def guidance_revisit(guidance_id: str, payload: dict | None = None) -> dict:
    return _call(lambda: guidance.revisit(guidance_id, bool((payload or {}).get("forget_rule", True))))


@app.get("/api/rules")
def rules_list() -> dict:
    return {"rules": guidance.list_rules()}


@app.delete("/api/rules/{signature}", status_code=204)
def rules_delete(signature: str) -> None:
    _call(lambda: guidance.delete_rule(signature))


@app.get("/api/collections")
def collections_list(include_dismissed: bool = False) -> dict:
    return {"collections": grouping.list_collections(include_dismissed)}


@app.post("/api/collections", status_code=201)
def collections_create(payload: dict) -> dict:
    return _call(lambda: grouping.create_collection(str(payload.get("name") or ""), payload.get("members") or [], str(payload.get("description") or "")))


@app.get("/api/collections/{collection_id}")
def collections_get(collection_id: str) -> dict:
    return _call(lambda: grouping.get_collection(collection_id))


@app.patch("/api/collections/{collection_id}")
def collections_update(collection_id: str, payload: dict) -> dict:
    return _call(lambda: grouping.update_collection(collection_id, payload))


@app.get("/api/actions")
def actions_list(status: str = "") -> dict:
    return {"actions": grouping.list_actions(status)}


@app.post("/api/actions", status_code=201)
def actions_propose(payload: dict) -> dict:
    return _call(lambda: grouping.propose(str(payload.get("kind") or ""), payload.get("datasets") or [], payload.get("payload") or {}))


@app.post("/api/actions/{action_id}/{verb}")
def actions_verb(action_id: str, verb: str) -> dict:
    handlers = {"apply": grouping.apply, "undo": grouping.undo, "reject": grouping.reject}
    if verb not in handlers:
        raise HTTPException(status_code=404, detail="Not found.")
    return _call(lambda: handlers[verb](action_id))


# --- models (admin, except the status) --------------------------------------------------------

@app.get("/api/ai/status")
def ai_status() -> dict:
    """Whether a model is set up for each purpose, so the upload wizard can offer or hide the AI options."""
    return models.status()


@app.get("/api/models")
def models_get() -> dict:
    return models.public()


@app.put("/api/models")
def models_put(payload: dict) -> dict:
    return _call(lambda: models.save_update(payload))


@app.post("/api/models/test")
def models_test(payload: dict) -> dict:
    role = str(payload.get("role", ""))
    settings = payload.get("settings")
    return _call(lambda: llm.test(role, settings if isinstance(settings, dict) else {}))


# --- connections (admin) --------------------------------------------------------------------

@app.get("/api/connection-choices")
def connection_choices() -> dict:
    """Enabled connections anyone may choose as an upload target (names and types only)."""
    return connections.choices()


@app.get("/api/connections")
def connections_list(role: str = "") -> dict:
    return {"connections": connections.list_connections(role)}


@app.get("/api/connections/presets")
def connections_presets() -> dict:
    return connections.presets()


@app.post("/api/connections", status_code=201)
def connections_create(payload: dict) -> dict:
    return _call(lambda: connections.create(payload))


@app.get("/api/connections/{connection_id}")
def connections_get(connection_id: str) -> dict:
    return _call(lambda: connections.get(connection_id))


@app.patch("/api/connections/{connection_id}")
def connections_update(connection_id: str, payload: dict) -> dict:
    return _call(lambda: connections.update(connection_id, payload))


@app.delete("/api/connections/{connection_id}", status_code=204)
def connections_delete(connection_id: str) -> None:
    _call(lambda: connections.delete(connection_id))


@app.post("/api/connections/{connection_id}/test")
def connections_test(connection_id: str, payload: dict | None = None) -> dict:
    return _call(lambda: connections.test(connection_id, bool((payload or {}).get("write", True))))


@app.get("/api/connections/{connection_id}/browse")
def connections_browse(connection_id: str, prefix: str = "") -> dict:
    return _call(lambda: sources.browse(connection_id, prefix))


@app.post("/api/connections/{connection_id}/register", status_code=201)
def connections_register(connection_id: str, payload: dict) -> dict:
    return _call(lambda: sources.register(connection_id, payload))


# --- contract, audit, jobs ------------------------------------------------------------------

@app.get("/api/contract/manifest")
def contract_manifest() -> dict:
    return contract.manifest()


@app.get("/api/contract/datasets/{dataset_id}")
def contract_dataset(dataset_id: str) -> dict:
    return _call(lambda: contract.entry(catalog.get_dataset(dataset_id)))


@app.get("/api/audit")
def audit_list(action: str = "", dataset_id: str = "", limit: int = 100, offset: int = 0) -> dict:
    return audit.list_entries(action, dataset_id, limit, offset)


@app.get("/api/audit/export")
def audit_export() -> Response:
    return Response(audit.export_csv(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="importflow-audit.csv"'})


@app.get("/api/jobs")
def jobs_list() -> dict:
    return {"jobs": jobs.status()}


@app.post("/api/jobs/rescan")
def jobs_rescan() -> dict:
    return {"queued": jobs.rescan_all()}


# --- the UI ---------------------------------------------------------------------------------

@app.get("/")
def index():
    page = DIST / "index.html"
    if page.is_file():
        return FileResponse(page)
    return {"message": "ImportFlow API is running. Build frontend/ to serve the UI.", "mcp_path": "/mcp"}


@app.get("/{asset_path:path}")
def frontend(asset_path: str):
    if asset_path.startswith("api") or asset_path == "mcp" or asset_path.startswith("mcp/"):
        raise HTTPException(status_code=404, detail="Not found.")
    candidate = _safe_file(asset_path)
    if candidate is not None:
        return FileResponse(candidate)
    if "." in Path(asset_path).name:
        raise HTTPException(status_code=404, detail="Not found.")
    page = DIST / "index.html"
    if page.is_file():
        return FileResponse(page)
    raise HTTPException(status_code=404, detail="Not found.")


def _safe_file(asset_path: str) -> Path | None:
    if not asset_path or ".." in asset_path.split("/"):
        return None
    candidate = (DIST / asset_path).resolve()
    if not candidate.is_relative_to(DIST.resolve()):
        return None
    return candidate if candidate.is_file() else None
