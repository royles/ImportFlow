"""Language models ImportFlow may call, and which job each one does.

An admin adds one or more models (any OpenAI-compatible endpoint such as Cloudera AI
Inference, vLLM or Ollama; Anthropic; or Amazon Bedrock). API keys are sealed with
`secret_store` and never returned. Each *purpose* (a place in ImportFlow that asks a model
something) can be switched off or given its own model, so a feature never uses a model the
admin did not choose for it. With no model configured every purpose falls back to rules.

A model can also come from the environment (`IMPORTFLOW_LLM_BASE_URL`, `IMPORTFLOW_LLM_MODEL`
and `IMPORTFLOW_LLM_API_KEY`), which shows up here as the read-only model `environment`.
"""

import os
import re

from backend import audit, db, netguard, secret_store
from backend.errors import BadRequest, NotFound
from backend.settings import env, env_flag, env_int

ENV_ID = "environment"
PROVIDERS = {"openai": "OpenAI-compatible", "anthropic": "Anthropic", "bedrock": "Amazon Bedrock"}
SECRETS = {"openai": ("api_key",), "anthropic": ("api_key",), "bedrock": ("access_key_id", "secret_access_key", "session_token")}

# Every place a model is asked something. `sends` says what leaves the application, shown to admins.
PURPOSES = {
    "table_structure": {
        "label": "Read the top of a table file",
        "description": "Finds where the table starts in a CSV or spreadsheet sheet, and reads the lines above it (source, last update, owner) as metadata.",
        "sends": "The first rows of each CSV file or spreadsheet sheet (cells cut to 120 characters) and the file name.",
    },
}

PRESETS = {
    "openai": {"label": "OpenAI", "provider": "openai", "base_url": "https://api.openai.com/v1", "model_hint": "gpt-4o-mini", "internal": False},
    "anthropic": {"label": "Anthropic", "provider": "anthropic", "base_url": "https://api.anthropic.com", "model_hint": "claude-3-5-haiku-latest", "internal": False},
    "bedrock": {"label": "Amazon Bedrock", "provider": "bedrock", "base_url": "", "model_hint": "anthropic.claude-3-5-haiku-20241022-v1:0", "internal": False},
    "cloudera-ai-inference": {
        "label": "Cloudera AI Inference", "provider": "openai", "internal": True, "json_mode": False,
        "base_url": "https://<domain>/namespaces/serving-default/endpoints/<endpoint>/v1", "model_hint": "the endpoint's model name",
        "note": "Use a CDP token as the API key. Mark it internal when the endpoint is on a private address.",
    },
    "vllm-or-ollama": {
        "label": "vLLM, Ollama or another local server", "provider": "openai", "internal": True, "json_mode": False,
        "base_url": "http://host:8000/v1", "model_hint": "llama3.1",
        "note": "Local servers usually need no key. Plain http is accepted only for internal models.",
    },
}

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_REGION = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")


def _context(mid: str, name: str) -> str:
    return f"model:{mid}:{name}"


def presets() -> dict:
    return {"providers": PROVIDERS, "presets": PRESETS, "secrets": {k: list(v) for k, v in SECRETS.items()}, "purposes": PURPOSES}


# --- the environment model --------------------------------------------------------------------

def _env_config() -> dict | None:
    provider = (env("LLM_PROVIDER", "openai") or "openai").lower()
    model = env("LLM_MODEL")
    if provider not in PROVIDERS or not model:
        return None
    if provider != "bedrock" and not env("LLM_BASE_URL") and provider != "anthropic":
        return None
    config = {
        "model": model, "base_url": env("LLM_BASE_URL") or ("https://api.anthropic.com" if provider == "anthropic" else ""), "internal": env_flag("LLM_INTERNAL"),
        "json_mode": env_flag("LLM_JSON_MODE", True), "timeout": env_int("LLM_TIMEOUT", 30, 5, 300), "max_tokens": env_int("LLM_MAX_TOKENS", 1500, 100, 8000),
        "verify_tls": env_flag("LLM_VERIFY_TLS", True), "ca_bundle": env("LLM_CA_BUNDLE"), "api_key_env": "IMPORTFLOW_LLM_API_KEY", "auth_header": "bearer",
        "region": env("LLM_REGION"),
    }
    return {"provider": provider, "config": config}


def _env_record() -> dict | None:
    found = _env_config()
    if found is None:
        return None
    return {"id": ENV_ID, "name": "Environment (IMPORTFLOW_LLM_*)", "provider": found["provider"], "config": db.dumps(found["config"]), "secrets": "{}",
            "is_default": 0, "disabled": 0, "last_test": "{}", "created_at": 0.0, "updated_at": 0.0}


# --- records ----------------------------------------------------------------------------------

def _load(conn, mid: str) -> dict:
    if mid == ENV_ID:
        found = _env_record()
    else:
        found = db.row(conn, "SELECT * FROM models WHERE id = ? OR name = ?", (mid, mid))
    if found is None:
        raise NotFound("There is no model with that id.")
    return found


def record(mid: str) -> dict:
    with db.connect() as conn:
        return _load(conn, mid)


def secrets_of(rec: dict) -> dict:
    sealed = db.loads(rec["secrets"], {})
    return {name: secret_store.unseal(value, _context(rec["id"], name)) for name, value in sealed.items()}


def public(rec: dict) -> dict:
    sealed = db.loads(rec["secrets"], {})
    config = db.loads(rec["config"], {})
    names = SECRETS.get(rec["provider"], ())
    key_from_env = bool(config.get("api_key_env") and os.environ.get(config["api_key_env"], "").strip())
    return {
        "id": rec["id"], "name": rec["name"], "provider": rec["provider"], "config": config,
        "secrets_set": {name: bool(sealed.get(name)) or (name == "api_key" and key_from_env) for name in names},
        "is_default": bool(rec["is_default"]), "disabled": bool(rec["disabled"]), "builtin": rec["id"] == ENV_ID,
        "last_test": db.loads(rec["last_test"], {}), "created_at": rec["created_at"], "updated_at": rec["updated_at"],
    }


def _all() -> list[dict]:
    with db.connect() as conn:
        items = db.rows(conn, "SELECT * FROM models ORDER BY name")
    found = _env_record()
    return ([found] if found else []) + items


def list_models() -> list[dict]:
    return [public(item) for item in _all()]


def get(mid: str) -> dict:
    return public(record(mid))


def check_config(provider: str, config: dict) -> dict:
    if provider not in PROVIDERS:
        raise BadRequest(f"The provider must be one of: {', '.join(PROVIDERS)}.")
    config = config or {}
    model = str(config.get("model") or "").strip()
    if not _MODEL.match(model):
        raise BadRequest("Enter the model name or id, for example the name your endpoint serves.")
    internal = bool(config.get("internal"))
    out = {
        "model": model, "internal": internal, "preset": str(config.get("preset") or "")[:40],
        "timeout": max(5, min(int(config.get("timeout") or 30), 300)), "max_tokens": max(100, min(int(config.get("max_tokens") or 1500), 8000)),
    }
    if provider in ("openai", "anthropic"):
        base = str(config.get("base_url") or ("https://api.anthropic.com" if provider == "anthropic" else "")).strip()
        if not base:
            raise BadRequest("Enter the endpoint's base URL, for example https://host/v1.")
        out["base_url"] = netguard.check_url(base, internal)
        out["verify_tls"] = bool(config.get("verify_tls", True))
        out["ca_bundle"] = str(config.get("ca_bundle") or "").strip()[:300]
        env_name = str(config.get("api_key_env") or "").strip()
        if env_name and not _ENV_NAME.match(env_name):
            raise BadRequest("api_key_env must be an environment variable name such as MY_LLM_KEY.")
        out["api_key_env"] = env_name
    if provider == "openai":
        out["json_mode"] = bool(config.get("json_mode", True))
        header = str(config.get("auth_header") or "bearer")
        if header not in ("bearer", "api-key"):
            raise BadRequest("auth_header must be bearer or api-key.")
        out["auth_header"] = header
    if provider == "bedrock":
        region = str(config.get("region") or "").strip()
        if not _REGION.match(region):
            raise BadRequest("Enter the AWS region, for example us-east-1.")
        out["region"] = region
    return out


def _check_secrets(provider: str, secrets: dict) -> dict:
    allowed = SECRETS[provider]
    unknown = sorted(set(secrets) - set(allowed))
    if unknown:
        raise BadRequest(f"These secrets do not apply to {PROVIDERS[provider]}: {', '.join(unknown)}.")
    return {key: str(value) for key, value in secrets.items() if value}


def create(payload: dict) -> dict:
    provider = str(payload.get("provider") or "")
    name = str(payload.get("name") or "").strip()
    if not _NAME.match(name):
        raise BadRequest("Names are 1 to 64 letters, digits, spaces, dots, dashes or underscores.")
    config = check_config(provider, payload.get("config") or {})
    secrets = _check_secrets(provider, payload.get("secrets") or {})
    mid = db.new_id("m")
    sealed = {key: secret_store.seal(value, _context(mid, key)) for key, value in secrets.items()}
    with db.connect() as conn:
        if conn.execute("SELECT 1 FROM models WHERE name = ?", (name,)).fetchone():
            raise BadRequest(f"There is already a model called {name}.")
        conn.execute("INSERT INTO models (id, name, provider, config, secrets, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (mid, name, provider, db.dumps(config), db.dumps(sealed), db.now(), db.now()))
    if payload.get("is_default") or len(_all()) == 1:
        set_default(mid)
    audit.record("model.create", model=mid, name=name, provider=provider, secrets=sorted(secrets))
    return get(mid)


def update(mid: str, payload: dict) -> dict:
    current = record(mid)
    if current["id"] == ENV_ID:
        raise BadRequest("The environment model is set by IMPORTFLOW_LLM_* variables; change them and restart.")
    fields: dict = {}
    if "name" in payload:
        name = str(payload["name"]).strip()
        if not _NAME.match(name):
            raise BadRequest("Names are 1 to 64 letters, digits, spaces, dots, dashes or underscores.")
        fields["name"] = name
    if "config" in payload:
        merged = {**db.loads(current["config"], {}), **(payload.get("config") or {})}
        fields["config"] = db.dumps(check_config(current["provider"], merged))
    rotated = []
    if "secrets" in payload or "clear_secrets" in payload:
        sealed = db.loads(current["secrets"], {})
        for key, value in _check_secrets(current["provider"], payload.get("secrets") or {}).items():
            sealed[key] = secret_store.seal(value, _context(current["id"], key))
            rotated.append(key)
        for key in payload.get("clear_secrets") or []:
            sealed.pop(str(key), None)
            rotated.append(str(key))
        fields["secrets"] = db.dumps(sealed)
    if "disabled" in payload:
        fields["disabled"] = 1 if payload["disabled"] else 0
        if payload["disabled"]:
            fields["is_default"] = 0
    if fields:
        fields["updated_at"] = db.now()
        with db.connect() as conn:
            conn.execute(f"UPDATE models SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", (*fields.values(), current["id"]))
    if payload.get("is_default"):
        set_default(current["id"])
    audit.record("model.update", model=current["id"], changed=sorted(k for k in fields if k != "updated_at"), rotated=sorted(rotated))
    return get(current["id"])


def set_default(mid: str) -> None:
    found = record(mid)
    if found["disabled"]:
        raise BadRequest("A disabled model cannot be the default.")
    if found["id"] == ENV_ID:
        with db.connect() as conn:
            conn.execute("UPDATE models SET is_default = 0")
        return
    with db.connect() as conn:
        conn.execute("UPDATE models SET is_default = 0")
        conn.execute("UPDATE models SET is_default = 1 WHERE id = ?", (found["id"],))


def delete(mid: str) -> None:
    current = record(mid)
    if current["id"] == ENV_ID:
        raise BadRequest("The environment model is set by IMPORTFLOW_LLM_* variables; unset them and restart.")
    with db.connect() as conn:
        conn.execute("DELETE FROM models WHERE id = ?", (current["id"],))
        conn.execute("UPDATE model_uses SET model_id = '' WHERE model_id = ?", (current["id"],))
    audit.record("model.delete", model=current["id"], name=current["name"])


# --- purposes ---------------------------------------------------------------------------------

def _default() -> dict | None:
    items = [item for item in _all() if not item["disabled"]]
    chosen = next((item for item in items if item["is_default"]), None)
    return chosen or (items[0] if items else None)


def uses() -> list[dict]:
    """Each purpose with whether it is on and the model that would answer it now (None when none is usable)."""
    with db.connect() as conn:
        saved = {row["purpose"]: row for row in db.rows(conn, "SELECT * FROM model_uses")}
    out = []
    for key, info in PURPOSES.items():
        row = saved.get(key)
        enabled = bool(row["enabled"]) if row else True
        chosen = for_purpose(key) if enabled else None
        out.append({"purpose": key, **info, "enabled": enabled, "model_id": row["model_id"] if row else "",
                    "effective_model": {"id": chosen["id"], "name": chosen["name"]} if chosen else None})
    return out


def set_uses(payload: dict) -> list[dict]:
    for key, value in (payload or {}).items():
        if key not in PURPOSES:
            raise BadRequest(f"Unknown purpose {key!r}. Purposes: {', '.join(PURPOSES)}.")
        model_id = str((value or {}).get("model_id") or "")
        if model_id:
            if record(model_id)["disabled"]:
                raise BadRequest("A disabled model cannot be chosen.")
        with db.connect() as conn:
            conn.execute("INSERT INTO model_uses (purpose, model_id, enabled) VALUES (?, ?, ?) ON CONFLICT(purpose) DO UPDATE SET model_id = excluded.model_id, enabled = excluded.enabled",
                         (key, model_id, 0 if (value or {}).get("enabled") is False else 1))
    audit.record("model.uses", purposes=sorted(payload or {}))
    return uses()


def for_purpose(purpose: str) -> dict | None:
    """The model record that answers `purpose`, or None when it is switched off or no model is set up."""
    if purpose not in PURPOSES:
        raise KeyError(purpose)
    with db.connect() as conn:
        row = db.row(conn, "SELECT * FROM model_uses WHERE purpose = ?", (purpose,))
    if row and not row["enabled"]:
        return None
    if row and row["model_id"]:
        try:
            chosen = record(row["model_id"])
        except NotFound:
            chosen = None
        if chosen and not chosen["disabled"]:
            return chosen
    return _default()


def status() -> dict:
    """What any signed-in user may know: which purposes have a model. No endpoints or names of keys."""
    items = uses()
    return {"available": any(item["effective_model"] for item in items),
            "purposes": {item["purpose"]: {"label": item["label"], "enabled": bool(item["effective_model"]), "model": (item["effective_model"] or {}).get("name", ""),
                                           "sends": item["sends"]} for item in items}}
