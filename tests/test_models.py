"""Model configuration: admin CRUD, sealed keys, SSRF checks, purposes, the environment model and the client."""

import pytest

import fake_llm
from helpers import Server


@pytest.fixture(scope="module")
def llm_server():
    server = Server(fake_llm.app).start()
    yield server
    server.stop()


@pytest.fixture(autouse=True)
def clean(llm_server):
    fake_llm.reset()
    yield


def add_model(client, server, **extra):
    body = {"name": "fake", "provider": "openai", "config": {"base_url": server.url + "/v1", "model": "tiny", "internal": True}, "secrets": {"api_key": "sk-secret-123"}}
    body.update(extra)
    reply = client.post("/api/models", json=body)
    assert reply.status_code == 201, reply.text
    return reply.json()


def test_a_model_is_saved_with_its_key_sealed_and_never_returned(client, llm_server, data_dir):
    made = add_model(client, llm_server)
    assert made["secrets_set"] == {"api_key": True} and made["is_default"] is True
    assert "sk-secret-123" not in client.get("/api/models").text
    assert "sk-secret-123" not in client.get(f"/api/models/{made['id']}").text
    from backend import db

    with db.connect() as conn:
        stored = conn.execute("SELECT secrets FROM models").fetchone()[0]
    assert "sk-secret-123" not in stored and "enc:v1:" in stored  # sealed with IMPORTFLOW_SECRET_KEY


def test_endpoints_are_checked_like_connections(client):
    private = {"name": "p", "provider": "openai", "config": {"base_url": "https://10.1.2.3/v1", "model": "m"}}
    refused = client.post("/api/models", json=private)
    assert refused.status_code == 400 and "internal" in refused.json()["detail"]
    assert client.post("/api/models", json={**private, "config": {"base_url": "http://example.com/v1", "model": "m"}}).status_code == 400  # http needs internal
    assert client.post("/api/models", json={**private, "config": {"base_url": "https://169.254.169.254/v1", "model": "m", "internal": True}}).status_code == 400
    assert client.post("/api/models", json={"name": "x", "provider": "other", "config": {}}).status_code == 400
    assert client.post("/api/models", json={**private, "config": {"base_url": "https://api.openai.com/v1", "model": "m"}, "secrets": {"bogus": "x"}}).status_code == 400


def test_test_button_round_trips_and_sends_the_key(client, llm_server):
    made = add_model(client, llm_server)
    fake_llm.state["replies"].append({"ok": True})
    result = client.post(f"/api/models/{made['id']}/test").json()
    assert result["ok"] is True
    sent = fake_llm.state["requests"][-1]
    assert sent["headers"]["authorization"] == "Bearer sk-secret-123" and sent["body"]["model"] == "tiny"
    assert client.get(f"/api/models/{made['id']}").json()["last_test"]["ok"] is True
    fake_llm.state["replies"].append(401)
    failed = client.post(f"/api/models/{made['id']}/test").json()
    assert failed["ok"] is False and "401" in failed["error"] and "sk-secret" not in failed["error"]


def test_json_mode_is_dropped_for_servers_that_refuse_it(client, llm_server):
    made = add_model(client, llm_server)
    fake_llm.state["reject_response_format"] = True
    assert client.post(f"/api/models/{made['id']}/test").json()["ok"] is True
    assert "response_format" not in fake_llm.state["requests"][-1]["body"]


def test_anthropic_models_use_the_messages_api(client, llm_server):
    made = client.post("/api/models", json={"name": "claude", "provider": "anthropic", "config": {"base_url": llm_server.url, "model": "claude-x", "internal": True},
                                            "secrets": {"api_key": "ak-1"}}).json()
    assert client.post(f"/api/models/{made['id']}/test").json()["ok"] is True
    sent = fake_llm.state["requests"][-1]
    assert sent["path"] == "/v1/messages" and sent["headers"]["x-api-key"] == "ak-1" and sent["body"]["system"]


def test_bedrock_uses_converse_with_the_saved_keys(client, monkeypatch):
    calls = {}

    class Fake:
        def converse(self, **kwargs):
            calls.update(kwargs)
            return {"output": {"message": {"content": [{"text": '{"ok": true}'}]}}, "usage": {"totalTokens": 9}}

    import boto3

    def fake_client(service, **kwargs):
        calls["client"] = (service, kwargs["region_name"], kwargs.get("aws_access_key_id"))
        return Fake()

    monkeypatch.setattr(boto3, "client", fake_client)
    made = client.post("/api/models", json={"name": "br", "provider": "bedrock", "config": {"model": "anthropic.claude-x", "region": "us-east-1"},
                                            "secrets": {"access_key_id": "AKIAX", "secret_access_key": "s"}})
    assert made.status_code == 201, made.text
    assert client.post(f"/api/models/{made.json()['id']}/test").json()["ok"] is True
    assert calls["client"] == ("bedrock-runtime", "us-east-1", "AKIAX") and calls["modelId"] == "anthropic.claude-x"
    assert client.post("/api/models", json={"name": "br2", "provider": "bedrock", "config": {"model": "m", "region": "nowhere"}}).status_code == 400


def test_purposes_can_be_switched_off_or_given_their_own_model(client, llm_server):
    assert client.get("/api/ai/status").json()["available"] is False
    first = add_model(client, llm_server)
    second = add_model(client, llm_server, name="second")
    status = client.get("/api/ai/status").json()
    assert status["available"] and status["purposes"]["table_structure"]["model"] == "fake"
    assert client.put("/api/models/uses", json={"table_structure": {"model_id": second["id"], "enabled": True}}).status_code == 200
    assert client.get("/api/ai/status").json()["purposes"]["table_structure"]["model"] == "second"
    client.put("/api/models/uses", json={"table_structure": {"enabled": False}})
    assert client.get("/api/ai/status").json()["available"] is False
    assert client.put("/api/models/uses", json={"nonsense": {"enabled": True}}).status_code == 400
    client.put("/api/models/uses", json={"table_structure": {"enabled": True, "model_id": second["id"]}})
    assert client.delete(f"/api/models/{second['id']}").status_code == 204
    assert client.get("/api/ai/status").json()["purposes"]["table_structure"]["model"] == "fake"  # back to the default
    client.patch(f"/api/models/{first['id']}", json={"disabled": True})
    assert client.get("/api/ai/status").json()["available"] is False


def test_rotating_and_clearing_a_key(client, llm_server):
    made = add_model(client, llm_server)
    client.patch(f"/api/models/{made['id']}", json={"secrets": {"api_key": "sk-new"}})
    client.post(f"/api/models/{made['id']}/test")
    assert fake_llm.state["requests"][-1]["headers"]["authorization"] == "Bearer sk-new"
    cleared = client.patch(f"/api/models/{made['id']}", json={"clear_secrets": ["api_key"]}).json()
    assert cleared["secrets_set"] == {"api_key": False}


def test_a_key_can_come_from_an_environment_variable(client, llm_server, monkeypatch):
    monkeypatch.setenv("MY_MODEL_KEY", "from-env")
    made = add_model(client, llm_server, secrets={}, config={"base_url": llm_server.url + "/v1", "model": "tiny", "internal": True, "api_key_env": "MY_MODEL_KEY"})
    assert made["secrets_set"]["api_key"] is True
    client.post(f"/api/models/{made['id']}/test")
    assert fake_llm.state["requests"][-1]["headers"]["authorization"] == "Bearer from-env"


def test_the_environment_model_is_read_only(client, llm_server, monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_LLM_BASE_URL", llm_server.url + "/v1")
    monkeypatch.setenv("IMPORTFLOW_LLM_MODEL", "env-model")
    monkeypatch.setenv("IMPORTFLOW_LLM_INTERNAL", "1")
    monkeypatch.setenv("IMPORTFLOW_LLM_API_KEY", "env-key")
    listed = client.get("/api/models").json()["models"]
    assert [m["id"] for m in listed] == ["environment"] and listed[0]["builtin"]
    assert client.get("/api/ai/status").json()["available"] is True
    assert client.post("/api/models/environment/test").json()["ok"] is True
    assert fake_llm.state["requests"][-1]["headers"]["authorization"] == "Bearer env-key"
    assert client.patch("/api/models/environment", json={"disabled": True}).status_code == 400
    assert client.delete("/api/models/environment").status_code == 400
    assert "env-key" not in client.get("/api/models").text


def test_bad_replies_and_failures_are_errors_not_crashes(client, llm_server):
    made = add_model(client, llm_server)
    fake_llm.state["replies"].append("this is not json")
    assert client.post(f"/api/models/{made['id']}/test").json()["ok"] is False
    fake_llm.state["replies"].extend([503, 503])
    assert "503" in client.post(f"/api/models/{made['id']}/test").json()["error"]
    audit = client.get("/api/audit?action=model.call").json()
    assert audit["total"] == 2 and "sk-secret" not in str(audit) and "ping" not in str(audit)
