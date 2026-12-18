"""Model settings: one page, three roles, sealed keys that are never shown again, SSRF checks and the client."""

import json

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


def configure(client, server, **extra):
    body = {"openai": {"base_url": server.url + "/v1", "internal": True, "api_key": "sk-secret-123"},
            "llm": {"provider": "openai", "model": "tiny"}}
    body.update(extra)
    reply = client.put("/api/models", json=body)
    assert reply.status_code == 200, reply.text
    return reply.json()


def test_settings_are_saved_with_the_key_sealed_and_never_returned(client, llm_server, data_dir):
    saved = configure(client, llm_server)
    assert saved["openai"]["api_key_set"] is True and saved["openai"]["api_key_source"] == "saved"
    assert saved["llm"]["model"] == "tiny" and saved["vision"]["provider"] == "" and saved["speech"]["provider"] == ""
    for path in ("/api/models", "/api/ai/status", "/api/audit", "/api/meta"):
        assert "sk-secret-123" not in client.get(path).text, path
    assert "sk-secret-123" not in (data_dir / "model_settings.json").read_text()
    assert client.get("/api/ai/status").json()["roles"]["llm"] == {"enabled": True, "model": "tiny"}


def test_a_blank_key_keeps_the_saved_one_and_clear_removes_it(client, llm_server):
    configure(client, llm_server)
    kept = client.put("/api/models", json={"openai": {"api_key": ""}, "llm": {"provider": "openai", "model": "tiny2"}}).json()
    assert kept["openai"]["api_key_set"] is True and kept["llm"]["model"] == "tiny2"
    fake_llm.state["replies"].append({"ok": True})
    assert client.post("/api/models/test", json={"role": "llm"}).json()["ok"] is True
    assert fake_llm.state["requests"][-1]["headers"]["authorization"] == "Bearer sk-secret-123"
    cleared = client.put("/api/models", json={"clear": ["openai.api_key"]}).json()
    assert cleared["openai"]["api_key_set"] is False and cleared["openai"]["api_key_source"] == "none"


def test_a_key_can_be_pasted_with_no_secret_key_configured(client, llm_server, monkeypatch):
    monkeypatch.delenv("IMPORTFLOW_SECRET_KEY")
    monkeypatch.setenv("CDSW_APP_PORT", "8100")
    configure(client, llm_server, openai={"base_url": llm_server.url + "/v1", "internal": True, "api_key": "sk-pasted-4242"})
    fake_llm.state["replies"].append({"ok": True})
    assert client.post("/api/models/test", json={"role": "llm"}).json()["ok"] is True
    assert fake_llm.state["requests"][-1]["headers"]["authorization"] == "Bearer sk-pasted-4242"
    everything = "".join(client.get(path).text for path in ("/api/models", "/api/ai/status", "/api/audit", "/api/meta"))
    assert "sk-pasted-4242" not in everything


def test_addresses_are_checked_like_connections(client):
    assert client.put("/api/models", json={"openai": {"base_url": "http://127.0.0.1:9/v1"}}).status_code == 400
    assert client.put("/api/models", json={"openai": {"base_url": "file:///etc/passwd"}}).status_code == 400
    assert client.put("/api/models", json={"openai": {"base_url": "https://169.254.169.254/v1"}}).status_code == 400
    assert client.put("/api/models", json={"bedrock": {"region": "nowhere!"}}).status_code == 400
    assert client.put("/api/models", json={"bedrock": {"access_key_id": "AKIAX"}}).status_code == 400
    assert client.put("/api/models", json={"llm": {"provider": "openai", "model": ""}}).status_code == 400
    assert client.put("/api/models", json={"speech": {"provider": "bedrock", "model": "m"}}).status_code == 400
    assert client.put("/api/models", json={"llm": {"provider": "same"}}).status_code == 400


def test_test_uses_the_unsaved_page_values(client, llm_server):
    assert client.post("/api/models/test", json={"role": "llm"}).json()["skipped"] is True
    fake_llm.state["replies"].append({"ok": True})
    page = {"openai": {"base_url": llm_server.url + "/v1", "internal": True, "api_key": "typed-not-saved"}, "llm": {"provider": "openai", "model": "draft-model"}}
    result = client.post("/api/models/test", json={"role": "llm", "settings": page}).json()
    assert result["ok"] is True and "draft-model" in result["detail"]
    assert fake_llm.state["requests"][-1]["headers"]["authorization"] == "Bearer typed-not-saved"
    assert client.get("/api/models").json()["llm"]["provider"] == ""  # nothing was saved
    assert client.post("/api/models/test", json={"role": "bogus"}).status_code == 400


def test_json_mode_is_dropped_for_servers_that_refuse_it(client, llm_server):
    configure(client, llm_server)
    fake_llm.state["reject_response_format"] = True
    fake_llm.state["replies"].append({"ok": True})
    assert client.post("/api/models/test", json={"role": "llm"}).json()["ok"] is True
    assert ["response_format" in r["body"] for r in fake_llm.state["requests"]] == [True, False]


def test_vision_sends_the_image_and_can_follow_the_llm(client, llm_server):
    configure(client, llm_server, vision={"provider": "same"})
    assert client.get("/api/ai/status").json()["roles"]["vision"] == {"enabled": True, "model": "tiny"}
    fake_llm.state["replies"].append("ok")
    assert client.post("/api/models/test", json={"role": "vision"}).json()["ok"] is True
    content = fake_llm.state["requests"][-1]["body"]["messages"][1]["content"]
    assert content[1]["type"] == "image_url" and content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    configure(client, llm_server, vision={"provider": "openai", "model": "seer"})
    fake_llm.state["replies"].append("ok")
    client.post("/api/models/test", json={"role": "vision"})
    assert fake_llm.state["requests"][-1]["body"]["model"] == "seer"


def test_speech_posts_audio_to_the_transcriptions_endpoint(client, llm_server):
    configure(client, llm_server, speech={"provider": "openai", "model": "whisper-1"})
    fake_llm.state["replies"].append("hi there")
    result = client.post("/api/models/test", json={"role": "speech"}).json()
    assert result["ok"] is True
    sent = fake_llm.state["requests"][-1]
    assert sent["path"] == "/v1/audio/transcriptions" and sent["headers"]["authorization"] == "Bearer sk-secret-123"
    assert b'name="model"' in sent["raw"] and b"whisper-1" in sent["raw"] and b"RIFF" in sent["raw"]


def test_bedrock_uses_converse_with_the_saved_keys(client, monkeypatch):
    calls = {}

    class Fake:
        def converse(self, **kwargs):
            calls.update(kwargs)
            return {"output": {"message": {"content": [{"text": '{"ok": true}'}]}}, "usage": {"totalTokens": 9}}

    import boto3

    def fake_client(service, **kwargs):
        calls["client"] = (service, kwargs["region_name"], kwargs.get("aws_access_key_id"), kwargs.get("aws_secret_access_key"))
        return Fake()

    monkeypatch.setattr(boto3, "client", fake_client)
    reply = client.put("/api/models", json={"bedrock": {"region": "us-east-1", "access_key_id": "AKIAX", "secret_access_key": "s3cret"},
                                            "llm": {"provider": "bedrock", "model": "anthropic.claude-x", "region": "us-west-2"}})
    assert reply.status_code == 200 and reply.json()["bedrock"]["secret_access_key_set"] is True and "s3cret" not in reply.text
    assert client.post("/api/models/test", json={"role": "llm"}).json()["ok"] is True
    assert calls["client"] == ("bedrock-runtime", "us-west-2", "AKIAX", "s3cret") and calls["modelId"] == "anthropic.claude-x"


def test_the_environment_supplies_defaults(client, llm_server, monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_LLM_BASE_URL", llm_server.url + "/v1")
    monkeypatch.setenv("IMPORTFLOW_LLM_INTERNAL", "1")
    monkeypatch.setenv("IMPORTFLOW_LLM_API_KEY", "env-key")
    monkeypatch.setenv("IMPORTFLOW_LLM_MODEL", "env-model")
    page = client.get("/api/models").json()
    assert page["llm"]["model"] == "env-model" and page["llm"]["from_environment"] is True and page["openai"]["api_key_source"] == "environment"
    fake_llm.state["replies"].append({"ok": True})
    assert client.post("/api/models/test", json={"role": "llm"}).json()["ok"] is True
    assert fake_llm.state["requests"][-1]["headers"]["authorization"] == "Bearer env-key"
    assert "env-key" not in client.get("/api/models").text
    saved = configure(client, llm_server, llm={"provider": "none"})  # a saved choice beats the environment
    assert saved["llm"]["provider"] == "none" and client.get("/api/ai/status").json()["available"] is False


def test_bad_replies_and_failures_are_errors_not_crashes(client, llm_server):
    configure(client, llm_server)
    fake_llm.state["replies"].append("this is not json")
    assert client.post("/api/models/test", json={"role": "llm"}).json()["ok"] is False
    fake_llm.state["replies"].extend([503, 503])
    assert "503" in client.post("/api/models/test", json={"role": "llm"}).json()["detail"]
    audit = client.get("/api/audit?action=model.call").json()
    assert audit["total"] == 2 and "sk-secret" not in str(audit) and "ping" not in str(audit)
    assert json.dumps(audit).count("tiny") >= 2


def test_the_flow_service_document_reports_a_model_once_it_is_set_up(client, llm_server):
    before = {n["capability"]: n for n in client.get("/.well-known/flow-service.json").json()["needs"]}
    assert before["llm.chat"]["configured"] is False
    configure(client, llm_server)
    text = client.get("/.well-known/flow-service.json").text
    after = {n["capability"]: n for n in json.loads(text)["needs"]}
    assert after["llm.chat"]["configured"] is True and after["llm.vision"]["configured"] is False
    assert llm_server.url not in text and "tiny" not in text and "sk-secret" not in text
