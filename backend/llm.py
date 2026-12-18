"""Calls to a configured language model.

Everything a model returns is untrusted text: callers must parse it into a fixed shape and
check every field against the data before using it. Calls never raise past `LlmError`, which
callers turn into "use the rules instead". Prompts and replies are not logged or audited; the
audit log records only the purpose, the model, how much was sent and the outcome.
"""

import json
import os
import re
import time
from pathlib import Path

import httpx

from backend import audit, db, models, netguard
from backend.errors import BadRequest

MAX_REPLY_BYTES = 2 * 1024 * 1024


class LlmError(Exception):
    pass


def _api_key(rec: dict, config: dict) -> str:
    key = models.secrets_of(rec).get("api_key", "")
    if key:
        return key
    name = config.get("api_key_env") or ""
    if name and os.environ.get(name, "").strip():
        return os.environ[name].strip()
    if rec["id"] == models.ENV_ID:
        path = os.environ.get("IMPORTFLOW_LLM_API_KEY_FILE", "").strip()
        if path:
            try:
                return Path(path).read_text().strip()
            except OSError:
                raise LlmError("IMPORTFLOW_LLM_API_KEY_FILE cannot be read.") from None
    return ""


def _verify(config: dict):
    if not config.get("verify_tls", True):
        return False
    bundle = config.get("ca_bundle")
    if bundle:
        if not Path(bundle).is_file():
            raise LlmError("The CA bundle file does not exist.")
        return bundle
    return True


def _post(url: str, headers: dict, body: dict, config: dict) -> dict:
    last = ""
    for attempt in range(2):
        try:
            with httpx.Client(timeout=config.get("timeout", 30), follow_redirects=False, verify=_verify(config)) as client:
                reply = client.post(url, headers=headers, json=body)
        except httpx.HTTPError as exc:
            last = f"The model endpoint did not answer ({type(exc).__name__})."
            time.sleep(0.5 * (attempt + 1))
            continue
        if reply.status_code in (429, 500, 502, 503, 504) and attempt == 0:
            last = f"The model endpoint answered {reply.status_code}."
            time.sleep(1.0)
            continue
        if len(reply.content) > MAX_REPLY_BYTES:
            raise LlmError("The model's reply was too large.")
        if 300 <= reply.status_code < 400:
            raise LlmError("The model endpoint redirected, which is not followed.")
        if reply.status_code >= 400:
            detail = ""
            try:
                err = reply.json().get("error")
                detail = str(err.get("message") if isinstance(err, dict) else err or "")[:200]
            except ValueError:
                pass
            error = LlmError(f"The model endpoint answered {reply.status_code}{': ' + detail if detail else ''}.")
            error.status = reply.status_code  # type: ignore[attr-defined]
            raise error
        try:
            return reply.json()
        except ValueError:
            raise LlmError("The model endpoint did not return JSON.") from None
    raise LlmError(last or "The model endpoint did not answer.")


def _openai(rec: dict, config: dict, system: str, user: str, max_tokens: int, want_json: bool) -> tuple[str, dict]:
    key = _api_key(rec, config)
    headers = {"Content-Type": "application/json"}
    if key:
        headers["api-key" if config.get("auth_header") == "api-key" else "Authorization"] = key if config.get("auth_header") == "api-key" else f"Bearer {key}"
    body = {"model": config["model"], "temperature": 0, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    url = config["base_url"].rstrip("/") + "/chat/completions"
    if want_json and config.get("json_mode", True):
        try:
            data = _post(url, headers, {**body, "response_format": {"type": "json_object"}}, config)
        except LlmError as exc:
            if getattr(exc, "status", 0) not in (400, 422):
                raise
            data = _post(url, headers, body, config)
    else:
        data = _post(url, headers, body, config)
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise LlmError("The model's reply had no message.") from None
    return str(text or ""), data.get("usage") or {}


def _anthropic(rec: dict, config: dict, system: str, user: str, max_tokens: int) -> tuple[str, dict]:
    key = _api_key(rec, config)
    if not key:
        raise LlmError("No API key is set for this model.")
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    body = {"model": config["model"], "max_tokens": max_tokens, "temperature": 0, "system": system, "messages": [{"role": "user", "content": user}]}
    data = _post(config["base_url"].rstrip("/") + "/v1/messages", headers, body, config)
    try:
        text = "".join(block.get("text", "") for block in data["content"] if block.get("type") == "text")
    except (KeyError, TypeError, AttributeError):
        raise LlmError("The model's reply had no text.") from None
    return text, data.get("usage") or {}


def _bedrock(rec: dict, config: dict, system: str, user: str, max_tokens: int) -> tuple[str, dict]:
    import boto3
    from botocore.config import Config

    secrets = models.secrets_of(rec)
    kwargs = {}
    if secrets.get("access_key_id") and secrets.get("secret_access_key"):
        kwargs = {"aws_access_key_id": secrets["access_key_id"], "aws_secret_access_key": secrets["secret_access_key"],
                  "aws_session_token": secrets.get("session_token") or None}
    client = boto3.client("bedrock-runtime", region_name=config["region"], config=Config(read_timeout=config.get("timeout", 30), retries={"max_attempts": 2}), **kwargs)
    try:
        data = client.converse(modelId=config["model"], system=[{"text": system}], messages=[{"role": "user", "content": [{"text": user}]}],
                               inferenceConfig={"maxTokens": max_tokens, "temperature": 0})
        text = "".join(block.get("text", "") for block in data["output"]["message"]["content"])
    except (KeyError, TypeError):
        raise LlmError("The model's reply had no text.") from None
    except Exception as exc:  # botocore errors carry the service's message, which holds no secrets
        raise LlmError(f"Bedrock answered with an error: {str(exc).splitlines()[0][:200]}") from None
    return text, data.get("usage") or {}


def complete(purpose: str, system: str, user: str, want_json: bool = False, record: dict | None = None) -> dict:
    """Ask the model chosen for `purpose`. Returns {text, model, usage, ms}. Raises LlmError, also when none is set up."""
    rec = record or models.for_purpose(purpose)
    if rec is None:
        raise LlmError("No model is set up for this.")
    config = json.loads(rec["config"])
    started = time.monotonic()
    ok, usage = False, {}
    try:
        if rec["provider"] != "bedrock":
            try:
                netguard.check_url(config["base_url"], bool(config.get("internal")))
            except BadRequest as exc:
                raise LlmError(str(exc)) from None
        max_tokens = int(config.get("max_tokens", 1500))
        if rec["provider"] == "openai":
            text, usage = _openai(rec, config, system, user, max_tokens, want_json)
        elif rec["provider"] == "anthropic":
            text, usage = _anthropic(rec, config, system, user, max_tokens)
        else:
            text, usage = _bedrock(rec, config, system, user, max_tokens)
        ok = True
        return {"text": text, "model": rec["name"], "model_id": rec["id"], "usage": usage, "ms": int((time.monotonic() - started) * 1000)}
    finally:
        audit.record("model.call", purpose=purpose, model=rec["id"], chars_sent=len(system) + len(user), ok=ok,
                     ms=int((time.monotonic() - started) * 1000), tokens=(usage or {}).get("total_tokens") or (usage or {}).get("totalTokens") or 0)


def parse_json(text: str) -> dict:
    """The JSON object in a model's reply (it may be wrapped in a code fence or prose). LlmError if there is none."""
    text = (text or "").strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    elif not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        text = text[start:end + 1] if 0 <= start < end else text
    try:
        value = json.loads(text)
    except ValueError:
        raise LlmError("The model's reply was not valid JSON.") from None
    if not isinstance(value, dict):
        raise LlmError("The model's reply was not a JSON object.")
    return value


def test(mid: str) -> dict:
    """A one-line round trip that proves the endpoint, key and model name work. Stores the outcome on the model."""
    rec = models.record(mid)
    ok, error, reply = False, "", {}
    try:
        reply = complete("table_structure", 'Reply with only this JSON: {"ok": true}', "ping", want_json=True, record=rec)
        parse_json(reply["text"])
        ok = True
    except LlmError as exc:
        if reply:
            exc = LlmError("The model answered, but not in JSON, which the features here need. A smaller model may not follow instructions well enough.")
        error = str(exc)
    result = {"ok": ok, "error": error, "ms": reply.get("ms", 0), "at": db.now()}
    if rec["id"] != models.ENV_ID:
        with db.connect() as conn:
            conn.execute("UPDATE models SET last_test = ? WHERE id = ?", (db.dumps(result), rec["id"]))
    return result
