"""Calls to the configured models: the primary LLM, the vision model and the speech-to-text model.

Everything a model returns is untrusted text: callers must parse it into a fixed shape and check
every field against the data before using it. Calls raise only `LlmError`, which callers turn into
"use the rules instead". Prompts, images, audio and replies are not logged or audited; the audit log
records only the feature, the role, the model, how much was sent and the outcome.
"""

import base64
import json
import re
import threading
import time
from contextlib import contextmanager

import httpx

from backend import audit, models, netguard
from backend.errors import BadRequest
from backend.settings import env, env_flag, env_int

MAX_REPLY_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_AUDIO_BYTES = 25 * 1024 * 1024

# A 1x1 white PNG and half a second of silence: the smallest real inputs for testing a vision and a speech model.
_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


class LlmError(Exception):
    pass


def _silence() -> bytes:
    import io
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * 8000)
    return buffer.getvalue()


def _verify():
    bundle = env("LLM_CA_BUNDLE")
    if bundle:
        return bundle
    return env_flag("LLM_VERIFY_TLS", True)


def _timeout() -> int:
    return env_int("LLM_TIMEOUT", 30, 5, 300)


_budget = threading.local()


@contextmanager
def limited(seconds: int, attempts: int = 1):
    """Within this block every model call gives up after `seconds` per request and tries `attempts` times:
    for calls a person is waiting on, where the rules are a fine answer."""
    before = getattr(_budget, "value", None)
    _budget.value = (seconds, attempts)
    try:
        yield
    finally:
        _budget.value = before


def _limits() -> tuple[int, int]:
    return getattr(_budget, "value", None) or (_timeout(), 2)


def _post(url: str, headers: dict, **body) -> dict:
    last = ""
    timeout, attempts = _limits()
    for attempt in range(attempts):
        try:
            with httpx.Client(timeout=timeout, follow_redirects=False, verify=_verify()) as client:
                reply = client.post(url, headers=headers, **body)
        except httpx.HTTPError as exc:
            last = f"The model server did not answer ({type(exc).__name__})."
            time.sleep(0.5 * (attempt + 1))
            continue
        if reply.status_code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
            last = f"The model server answered {reply.status_code}."
            time.sleep(1.0)
            continue
        if len(reply.content) > MAX_REPLY_BYTES:
            raise LlmError("The model's reply was too large.")
        if 300 <= reply.status_code < 400:
            raise LlmError("The model server redirected, which is not followed.")
        if reply.status_code >= 400:
            detail = ""
            try:
                err = reply.json().get("error")
                detail = str(err.get("message") if isinstance(err, dict) else err or "")[:200]
            except (ValueError, AttributeError):
                pass
            error = LlmError(f"The model server answered {reply.status_code}{': ' + detail if detail else ''}.")
            error.status = reply.status_code  # type: ignore[attr-defined]
            raise error
        try:
            return reply.json()
        except ValueError:
            raise LlmError("The model server did not return JSON.") from None
    raise LlmError(last or "The model server did not answer.")


def _headers(found: dict) -> dict:
    headers = {}
    if found.get("api_key"):
        headers["Authorization"] = f"Bearer {found['api_key']}"
    return headers


def _check_address(found: dict) -> None:
    try:
        netguard.check_url(found["base_url"], bool(found.get("internal")))
    except BadRequest as exc:
        raise LlmError(str(exc)) from None


def _openai_chat(found: dict, system: str, content, max_tokens: int, want_json: bool) -> tuple[str, dict]:
    body = {"model": found["model"], "temperature": 0, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}]}
    url = found["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json", **_headers(found)}
    if want_json:
        try:
            data = _post(url, headers, json={**body, "response_format": {"type": "json_object"}})
        except LlmError as exc:
            if getattr(exc, "status", 0) not in (400, 422):
                raise
            data = _post(url, headers, json=body)  # the server does not support JSON mode
    else:
        data = _post(url, headers, json=body)
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise LlmError("The model's reply had no message.") from None
    return str(text or ""), data.get("usage") or {}


def _bedrock_converse(found: dict, system: str, blocks: list, max_tokens: int) -> tuple[str, dict]:
    import boto3
    from botocore.config import Config

    creds = found.get("credentials") or {}
    kwargs = {}
    if creds.get("access_key_id") and creds.get("secret_access_key"):
        kwargs = {"aws_access_key_id": creds["access_key_id"], "aws_secret_access_key": creds["secret_access_key"],
                  "aws_session_token": creds.get("session_token") or None}
    client = boto3.client("bedrock-runtime", region_name=found["region"], config=Config(read_timeout=_limits()[0], connect_timeout=min(10, _limits()[0]), retries={"max_attempts": _limits()[1]}), **kwargs)
    try:
        data = client.converse(modelId=found["model"], system=[{"text": system}], messages=[{"role": "user", "content": blocks}],
                               inferenceConfig={"maxTokens": max_tokens, "temperature": 0})
        text = "".join(block.get("text", "") for block in data["output"]["message"]["content"])
    except (KeyError, TypeError):
        raise LlmError("The model's reply had no text.") from None
    except Exception as exc:  # botocore errors carry the service's message, which holds no secrets
        raise LlmError(f"Bedrock answered with an error: {str(exc).splitlines()[0][:200]}") from None
    return text, data.get("usage") or {}


def _audited(feature: str, role: str, found: dict, sent: int, call):
    started = time.monotonic()
    ok, usage = False, {}
    try:
        result, usage = call()
        ok = True
        return {**result, "model": found["model"], "usage": usage, "ms": int((time.monotonic() - started) * 1000)}
    finally:
        audit.record("model.call", feature=feature, role=role, model=found["model"], bytes_sent=sent, ok=ok, ms=int((time.monotonic() - started) * 1000),
                     tokens=(usage or {}).get("total_tokens") or (usage or {}).get("totalTokens") or 0)


def _found(role: str, cfg: dict | None) -> dict:
    found = models.resolve(role, cfg)
    if found is None:
        raise LlmError(f"No {role} model is set up.")
    return found


def complete(feature: str, system: str, user: str, want_json: bool = False, role: str = "llm", cfg: dict | None = None) -> dict:
    """Ask the LLM. Returns {text, model, usage, ms}. Raises LlmError, also when none is set up."""
    found = _found(role, cfg)
    max_tokens = env_int("LLM_MAX_TOKENS", 1500, 100, 8000)

    def call():
        if found["provider"] == "openai":
            _check_address(found)
            text, usage = _openai_chat(found, system, user, max_tokens, want_json)
        else:
            text, usage = _bedrock_converse(found, system, [{"text": user}], max_tokens)
        return {"text": text}, usage

    return _audited(feature, role, found, len(system) + len(user), call)


def describe_image(feature: str, prompt: str, image: bytes, mime: str, system: str = "You read images faithfully.", cfg: dict | None = None) -> dict:
    """Ask the vision model about one image (a page or a picture). Returns {text, model, usage, ms}."""
    found = _found("vision", cfg)
    if len(image) > MAX_IMAGE_BYTES:
        raise LlmError("The image is too large to send.")
    if mime not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        raise LlmError("The vision model reads PNG, JPEG, WebP and GIF images.")
    max_tokens = env_int("LLM_MAX_TOKENS", 1500, 100, 8000)

    def call():
        if found["provider"] == "openai":
            _check_address(found)
            url = f"data:{mime};base64,{base64.b64encode(image).decode()}"
            content = [{"type": "text", "text": prompt}, {"type": "image_url", "image_url": {"url": url}}]
            text, usage = _openai_chat(found, system, content, max_tokens, False)
        else:
            blocks = [{"text": prompt}, {"image": {"format": mime.split("/")[1], "source": {"bytes": image}}}]
            text, usage = _bedrock_converse(found, system, blocks, max_tokens)
        return {"text": text}, usage

    return _audited(feature, "vision", found, len(prompt) + len(image), call)


def transcribe(feature: str, audio: bytes, filename: str = "audio.wav", mime: str = "audio/wav", cfg: dict | None = None) -> dict:
    """Turn a voice snippet into text with the speech model (an OpenAI-style /audio/transcriptions server)."""
    found = _found("speech", cfg)
    if len(audio) > MAX_AUDIO_BYTES:
        raise LlmError("The audio is too large to send.")

    def call():
        _check_address(found)
        url = found["base_url"].rstrip("/") + "/audio/transcriptions"
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename)[:80] or "audio"
        data = _post(url, _headers(found), data={"model": found["model"], "response_format": "json"}, files={"file": (safe, audio, mime)})
        text = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text, str):
            raise LlmError("The speech model's reply had no text.")
        return {"text": text}, {}

    return _audited(feature, "speech", found, len(audio), call)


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


def test(role: str, settings: dict | None = None) -> dict:
    """One small real request with what is on the page, saved or not: {ok, skipped, detail, latency_ms}."""
    if role not in models.ROLES:
        raise BadRequest(f"The role must be one of: {', '.join(models.ROLES)}.")
    cfg = models.apply_update(models.load(), settings or {})
    if models.resolve(role, cfg) is None:
        return {"ok": False, "skipped": True, "detail": "Nothing to test: choose a provider and enter a model id.", "latency_ms": 0}
    try:
        if role == "llm":
            reply = complete("test", 'Reply with only this JSON: {"ok": true}', "ping", want_json=True, cfg=cfg)
            parse_json(reply["text"])
            detail = f"{reply['model']} answered."
        elif role == "vision":
            reply = describe_image("test", "Reply with the single word: ok", _PNG, "image/png", cfg=cfg)
            detail = f"{reply['model']} read a test image."
        else:
            reply = transcribe("test", _silence(), "silence.wav", "audio/wav", cfg=cfg)
            detail = f"{reply['model']} transcribed a test clip."
    except LlmError as exc:
        text = str(exc)
        if role == "llm" and "not valid JSON" in text:
            text = "The model answered, but not in JSON, which the features here need. A smaller model may not follow instructions well enough."
        return {"ok": False, "detail": text, "latency_ms": 0}
    return {"ok": True, "detail": detail, "latency_ms": reply["ms"]}
