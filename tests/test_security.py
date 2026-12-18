"""Sign-in, CSRF, roles, token audiences, dataset permissions, MCP identity, Argon2id and the proxy opt-in."""

import asyncio
import json
import os
import tempfile
from contextlib import closing

import httpx
import pytest

import samples

PASSWORD = "correct horse battery"


@pytest.fixture(scope="module")
def app_url():
    from backend import db
    from backend.security import store
    from backend.storage import iceberg
    from tests.helpers import shared_app_server

    folder = tempfile.mkdtemp(prefix="importflow-auth-")
    saved = os.environ.get("IMPORTFLOW_DATA_DIR")
    os.environ["IMPORTFLOW_DATA_DIR"] = folder
    os.environ["IMPORTFLOW_AUTH"] = "on"
    db.reset_cache()
    iceberg._catalogs.clear()
    server = shared_app_server()
    for name, roles in (("boss", ["admin", "ux", "api", "mcp"]), ("ana", ["ux", "api", "mcp"]), ("ben", ["ux", "api", "mcp"]), ("viewer", ["ux"])):
        if store.get_user(name) is None:
            store.create_user(name, PASSWORD, roles)
    yield server.url
    os.environ["IMPORTFLOW_AUTH"] = "off"
    if saved is not None:
        os.environ["IMPORTFLOW_DATA_DIR"] = saved
    db.reset_cache()
    iceberg._catalogs.clear()


def login(url, name):
    http = httpx.Client(base_url=url, timeout=60, follow_redirects=False)
    reply = http.post("/api/auth/login", json={"username": name, "password": PASSWORD})
    assert reply.status_code == 200, reply.text
    http.headers["X-CSRF-Token"] = reply.json()["csrf"]
    return http


def token(url, name, audience):
    with closing(login(url, name)) as http:
        reply = http.post("/api/auth/tokens", json={"name": "test", "audience": audience})
        assert reply.status_code == 201, reply.text
        return reply.json()["token"]


def import_file(http, path, **data):
    reply = http.post("/api/datasets/import", files={"file": (path.name, path.read_bytes())}, data={"name": path.stem, **data})
    assert reply.status_code == 201, reply.text
    return reply.json()["dataset"]


def test_health_is_public_and_everything_else_needs_sign_in(app_url):
    with httpx.Client(base_url=app_url) as http:
        health = http.get("/api/health")
        assert health.status_code == 200 and not health.is_redirect
        assert http.get("/api/datasets").status_code == 401
        assert http.get("/api/auth/session").json()["user"] is None
        page = http.get("/")
        assert "default-src 'self'" in page.headers["content-security-policy"]
        assert page.headers["x-content-type-options"] == "nosniff" and page.headers["x-frame-options"] == "DENY"


def test_docs_pin_swagger_with_integrity_and_a_nonce(app_url):
    with httpx.Client(base_url=app_url) as http:
        docs = http.get("/docs")
        assert 'integrity="sha384-' in docs.text and "nonce-" in docs.headers["content-security-policy"]
        schema = http.get("/openapi.json").json()
        assert schema["paths"]["/api/datasets"]["get"]["security"] == [{"BearerToken": []}]
        assert "security" not in schema["paths"]["/api/health"]["get"]


def test_session_cookie_and_csrf(app_url, tmp_path):
    http = login(app_url, "ana")
    cookie = next(c for c in http.cookies.jar if c.name == "importflow_session")
    assert cookie.has_nonstandard_attr("HttpOnly")
    path = samples.customers_csv(tmp_path)
    no_csrf = http.post("/api/datasets/import", files={"file": (path.name, path.read_bytes())}, headers={"X-CSRF-Token": ""})
    assert no_csrf.status_code == 403
    http.post("/api/auth/logout")
    assert http.get("/api/datasets").status_code == 401


def test_connections_audit_and_users_are_admin_only(app_url):
    with closing(login(app_url, "ana")) as http:
        for path in ("/api/connections", "/api/audit", "/api/auth/users", "/api/connections/presets", "/api/models", "/api/models/presets", "/api/models/uses"):
            assert http.get(path).status_code == 403, path
        assert http.post("/api/connections", json={}).status_code == 403
        assert http.post("/api/models", json={}).status_code == 403
        assert http.put("/api/models/uses", json={}).status_code == 403
        assert http.post("/api/models/environment/test").status_code == 403
        assert http.get("/api/ai/status").status_code == 200
        assert http.post("/api/jobs/rescan").status_code == 403
        assert http.get("/api/connection-choices").status_code == 200
    with closing(login(app_url, "boss")) as http:
        assert http.get("/api/connections").status_code == 200
        assert http.get("/api/models").status_code == 200
        assert http.get("/api/audit").status_code == 200


def test_datasets_are_private_until_shared_or_public(app_url, tmp_path):
    with closing(login(app_url, "ana")) as ana, closing(login(app_url, "ben")) as ben:
        mine = import_file(ana, samples.customers_csv(tmp_path, "ana_customers.csv"), visibility="private")
        assert mine["owner"] == "ana" and mine["visibility"] == "private"
        assert ben.get(f"/api/datasets/{mine['id']}").status_code == 404
        assert mine["id"] not in [d["id"] for d in ben.get("/api/datasets").json()["datasets"]]
        assert ben.post("/api/query", json={"sql": f"SELECT * FROM {mine['slug']}"}).status_code == 400

        assert ana.put(f"/api/datasets/{mine['id']}/shares", json={"username": "ben", "role": "viewer"}).status_code == 200
        assert ben.get(f"/api/datasets/{mine['id']}/preview").status_code == 200
        assert ben.patch(f"/api/datasets/{mine['id']}", json={"name": "Mine now"}).status_code == 403
        extra = samples.customers_csv(tmp_path, "extra.csv", [("C-7001", "Nakatomi", "Hull", "n@example.com")])
        appended = ben.post("/api/datasets/import", files={"file": (extra.name, extra.read_bytes())}, data={"mode": "append", "dataset_id": mine["id"]})
        assert appended.status_code == 403

        ana.put(f"/api/datasets/{mine['id']}/shares", json={"username": "ben", "role": "editor"})
        appended = ben.post("/api/datasets/import", files={"file": (extra.name, extra.read_bytes())}, data={"mode": "append", "dataset_id": mine["id"]})
        assert appended.status_code == 201, appended.text
        assert ben.delete(f"/api/datasets/{mine['id']}").status_code == 400  # editors cannot delete
        assert ana.patch(f"/api/datasets/{mine['id']}", json={"visibility": "public"}).json()["visibility"] == "public"
        with closing(login(app_url, "viewer")) as viewer:
            assert viewer.get(f"/api/datasets/{mine['id']}").status_code == 200


def test_tokens_are_scoped_to_their_audience(app_url):
    api_token = token(app_url, "ana", ["api"])
    with httpx.Client(base_url=app_url) as http:
        assert http.get("/api/datasets", headers={"Authorization": f"Bearer {api_token}"}).status_code == 200
        bad = http.get("/api/datasets", headers={"Authorization": "Bearer if_pat_nonsense"})
        assert bad.status_code == 401 and 'error="invalid_token"' in bad.headers["www-authenticate"]
        assert http.post("/mcp", headers={"Authorization": f"Bearer {api_token}"}, json={}).status_code == 401
        unauth = http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert unauth.status_code == 401 and "resource_metadata=" in unauth.headers["www-authenticate"]


async def _call_mcp(url, bearer, tool, arguments):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    client = httpx.AsyncClient(headers={"Authorization": f"Bearer {bearer}"}, timeout=60)
    async with client, streamable_http_client(f"{url}/mcp", http_client=client) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await session.call_tool(tool, arguments)


def test_mcp_tools_run_as_the_token_owner(app_url, tmp_path):
    with closing(login(app_url, "ben")) as ben:
        private = import_file(ben, samples.regions_ods(tmp_path), visibility="private", name="Ben regions")
    mcp_token = token(app_url, "ana", ["mcp"])
    listed = asyncio.run(_call_mcp(app_url, mcp_token, "list_datasets", {}))
    assert not listed.is_error, listed
    names = [d["name"] for d in json.loads(listed.content[0].text)["datasets"]]
    assert "Ben regions" not in names

    csv_text = samples.customers_csv(tmp_path, "agent.csv").read_text()
    uploaded = asyncio.run(_call_mcp(app_url, mcp_token, "upload_file", {"filename": "agent.csv", "text": csv_text, "name": "Agent customers"}))
    assert not uploaded.is_error, uploaded
    body = json.loads(uploaded.content[0].text)
    assert body["dataset"]["owner"] == "ana" and body["classification"]["format"] == "delimited"
    queried = asyncio.run(_call_mcp(app_url, mcp_token, "query_datasets", {"sql": f"SELECT count(*) AS n FROM {body['dataset']['slug']}"}))
    assert json.loads(queried.content[0].text)["rows"] == [[8]]
    forbidden = asyncio.run(_call_mcp(app_url, mcp_token, "list_connections", {}))
    assert forbidden.is_error
    hidden = asyncio.run(_call_mcp(app_url, mcp_token, "describe_dataset", {"dataset": private["id"]}))
    assert hidden.is_error
    with closing(login(app_url, "boss")) as boss:
        entries = boss.get("/api/audit?action=upload.commit").json()["entries"]
        assert any(e["username"] == "ana" and e["surface"] == "mcp" for e in entries)


def test_passwords_use_argon2id():
    from backend.security import store

    assert store.hash_password("a long enough password").startswith("$argon2id$")


def test_the_proxy_header_needs_opt_in_and_a_secret(app_url, monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_TRUSTED_USER_HEADER", "X-Remote-User")
    with httpx.Client(base_url=app_url) as http:
        assert http.get("/api/datasets", headers={"X-Remote-User": "boss"}).status_code == 401
        monkeypatch.setenv("IMPORTFLOW_TRUSTED_USER_HEADER_OPT_IN", "yes")
        assert http.get("/api/datasets", headers={"X-Remote-User": "boss"}).status_code == 401
        secret = "s" * 40
        monkeypatch.setenv("IMPORTFLOW_TRUSTED_PROXY_SECRET", secret)
        assert http.get("/api/datasets", headers={"X-Remote-User": "boss", "X-ImportFlow-Proxy-Secret": "wrong"}).status_code == 401
        session = http.get("/api/auth/session", headers={"X-Remote-User": "proxyuser", "X-ImportFlow-Proxy-Secret": secret}).json()
        assert session["user"]["username"] == "proxyuser" and "admin" not in session["user"]["roles"]


def test_guidance_is_only_shown_to_people_who_see_both_datasets(app_url, tmp_path):
    with closing(login(app_url, "ana")) as ana, closing(login(app_url, "ben")) as ben:
        import_file(ana, samples.customers_csv(tmp_path, "g1.csv", [(f"G-{i}", f"Name {i}", "X", f"{i}@a.example") for i in range(8)]),
                    visibility="private", name="Group A")
        import_file(ana, samples.customers_csv(tmp_path, "g2.csv", [(f"H-{i}", f"Other {i}", "Y", f"{i}@b.example") for i in range(8)]),
                    visibility="private", name="Group B")
        assert any("Group" in g["question"] for g in ana.get("/api/guidance").json()["guidance"])
        assert not any("Group" in g["question"] for g in ben.get("/api/guidance").json()["guidance"])
