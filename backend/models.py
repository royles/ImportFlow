"""The models ImportFlow may ask, set up on one page as in ChartFlow.

Two sets of provider credentials (Amazon Bedrock; any OpenAI-compatible server such as
Cloudera AI Inference, vLLM or Ollama) and three roles, each with a provider and a model id:

- `llm`: the primary language model, for reading and interpreting text.
- `vision`: a vision model, for reading scanned pages and images (OCR).
- `speech`: a speech-to-text model, for turning voice snippets into text.

A role set to "none" is never called and its features fall back to rules, which is also what
happens when nothing is set up. Settings are saved as JSON in the data directory with
owner-only permissions. Secrets are also encrypted (`secret_store`) and never sent back: the
API only says whether each is set. A blank secret keeps the saved one; to remove one, list it
in `clear` as `provider.field`.

The environment can supply defaults: `IMPORTFLOW_LLM_BASE_URL`, `IMPORTFLOW_LLM_API_KEY` (or
`_API_KEY_FILE`), `IMPORTFLOW_LLM_INTERNAL`, `IMPORTFLOW_LLM_REGION`, and for a role with no
saved choice `IMPORTFLOW_LLM_MODEL` (+ `IMPORTFLOW_LLM_PROVIDER`), `IMPORTFLOW_VISION_MODEL`,
`IMPORTFLOW_SPEECH_MODEL`.
"""

import copy
import json
import os
import re
import threading
from pathlib import Path

from backend import audit, netguard, secret_store
from backend.errors import BadRequest
from backend.settings import data_dir, env, env_flag

SECRET_FIELDS = {"bedrock": ("access_key_id", "secret_access_key", "session_token"), "openai": ("api_key",)}
DEFAULT_BASE_URL = "https://api.openai.com/v1"

ROLES = {
    "llm": {"providers": ("none", "bedrock", "openai"), "env": "LLM_MODEL"},
    "vision": {"providers": ("none", "same", "bedrock", "openai"), "env": "VISION_MODEL"},
    "speech": {"providers": ("none", "openai"), "env": "SPEECH_MODEL"},
}

# Every place a role is used, and what leaves the application when it is. Shown on the Models page.
FEATURES = {
    "table_structure": {
        "role": "llm", "label": "Read the top of a table file",
        "sends": "The first rows of each CSV file or spreadsheet sheet (cells cut to 120 characters) and the file name.",
    },
}

_USE = {"provider": "", "model": "", "base_url": "", "region": ""}  # provider "": nothing saved, so the environment decides
DEFAULTS = {
    "bedrock": {"region": "", "access_key_id": "", "secret_access_key": "", "session_token": ""},
    "openai": {"base_url": "", "internal": False, "api_key": ""},
    **{role: dict(_USE) for role in ROLES},
}

_lock = threading.Lock()
_REGION = re.compile(r"^[a-z0-9-]+$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")


def _path() -> Path:
    return data_dir() / "model_settings.json"


def _context(provider: str, field: str) -> str:
    return f"model:{provider}:{field}"


def load() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    try:
        stored = json.loads(_path().read_text())
    except (FileNotFoundError, ValueError):
        return cfg
    for section, fields in DEFAULTS.items():
        saved = stored.get(section)
        if isinstance(saved, dict):
            for key in fields:
                if key in saved:
                    cfg[section][key] = saved[key]
    return cfg


def _save(cfg: dict) -> None:
    path = _path()
    temp = path.with_suffix(".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(cfg, handle, indent=2)
    os.replace(temp, path)


def save_update(payload: dict) -> dict:
    with _lock:
        before = load()
        cfg = apply_update(before, payload)
        _save(cfg)
    plain = [f"{s}.{k}" for s in ("bedrock", "openai") for k in cfg[s] if k not in SECRET_FIELDS[s] and cfg[s][k] != before[s][k]]
    changed = sorted(plain + [role for role in ROLES if cfg[role] != before[role]])
    secrets = sorted(f"{s}.{k}" for s, keys in SECRET_FIELDS.items() for k in keys if cfg[s][k] != before[s][k])
    from backend import interpret

    interpret.reset_pause()
    audit.record("model.settings", changed=changed, secrets_changed=secrets)
    return public(cfg)


def apply_update(current: dict, payload: dict) -> dict:
    """`current` with `payload` applied and checked; nothing is saved. A blank secret keeps what is saved."""
    if not isinstance(payload, dict):
        raise BadRequest("Settings must be an object.")
    cfg = copy.deepcopy(current)
    for provider, secrets in SECRET_FIELDS.items():
        section = payload.get(provider)
        if not isinstance(section, dict):
            continue
        for key in DEFAULTS[provider]:
            if key not in section:
                continue
            if key == "internal":
                cfg[provider][key] = bool(section[key])
                continue
            value = str(section[key] or "").strip()
            if key in secrets:
                if value:
                    cfg[provider][key] = secret_store.seal(value, _context(provider, key))
                continue
            cfg[provider][key] = value
    for item in payload.get("clear") or []:
        provider, _, field = str(item).partition(".")
        if field in SECRET_FIELDS.get(provider, ()):
            cfg[provider][field] = ""
    for role in ROLES:
        section = payload.get(role)
        if isinstance(section, dict):
            for key in _USE:
                if key in section:
                    cfg[role][key] = str(section[key] or "").strip()
    _validate(cfg)
    return cfg


def _validate(cfg: dict) -> None:
    bedrock, openai = cfg["bedrock"], cfg["openai"]
    if bedrock["region"] and not _REGION.match(bedrock["region"]):
        raise BadRequest("The AWS region should look like us-east-1.")
    if bool(bedrock["access_key_id"]) != bool(bedrock["secret_access_key"]):
        raise BadRequest("Set both the AWS access key id and secret access key, or neither.")
    if bedrock["session_token"] and not bedrock["access_key_id"]:
        raise BadRequest("A session token needs an access key id and secret access key.")
    internal = effective_internal(cfg)
    if openai["base_url"]:
        netguard.check_url(openai["base_url"], internal)
    for role, info in ROLES.items():
        section = cfg[role]
        if section["provider"] not in ("",) + info["providers"]:
            raise BadRequest(f"The {role} provider must be one of: {', '.join(info['providers'])}.")
        if section["region"] and not _REGION.match(section["region"]):
            raise BadRequest(f"The {role} AWS region should look like us-west-2.")
        if section["base_url"]:
            netguard.check_url(section["base_url"], internal)
        if section["provider"] in ("none", "same"):
            section["model"] = ""
        elif section["provider"] and not _MODEL.match(section["model"]):
            raise BadRequest(f"Enter a {role} model id.")


# --- what is in effect ------------------------------------------------------------------------

def _env_key() -> str:
    key = env("LLM_API_KEY")
    if key:
        return key
    path = env("LLM_API_KEY_FILE")
    if path:
        try:
            return Path(path).read_text().strip()
        except OSError:
            return ""
    return ""


def api_key(cfg: dict) -> tuple[str, str]:
    """(the OpenAI-compatible API key, where it came from: saved, environment or none)."""
    saved = secret_store.unseal(cfg["openai"]["api_key"], _context("openai", "api_key"))
    if saved:
        return saved, "saved"
    key = _env_key()
    return (key, "environment") if key else ("", "none")


def bedrock_credentials(cfg: dict) -> dict:
    bedrock = cfg["bedrock"]
    if not bedrock["access_key_id"]:
        return {}
    return {name: secret_store.unseal(bedrock[name], _context("bedrock", name)) for name in SECRET_FIELDS["bedrock"]}


def effective_region(cfg: dict) -> str:
    return cfg["bedrock"]["region"] or env("LLM_REGION") or os.environ.get("AWS_REGION", "") or os.environ.get("AWS_DEFAULT_REGION", "") or "us-east-1"


def effective_base_url(cfg: dict) -> str:
    return cfg["openai"]["base_url"] or env("LLM_BASE_URL") or DEFAULT_BASE_URL


def effective_internal(cfg: dict) -> bool:
    return bool(cfg["openai"]["internal"]) or env_flag("LLM_INTERNAL")


def _role(cfg: dict, role: str) -> dict:
    """The role's saved choice, or the environment's when nothing is saved for it."""
    section = dict(cfg[role])
    name = ROLES[role]["env"]
    if not section["provider"] and env(name):
        provider = (env("LLM_PROVIDER", "openai") or "openai").lower() if role == "llm" else "openai"
        section.update(provider=provider, model=env(name), from_environment=True)
    return section


def resolve(role: str, cfg: dict | None = None) -> dict | None:
    """How to call `role`: provider, model id, address and credentials. None when it is off or not set up."""
    cfg = cfg or load()
    section = _role(cfg, role)
    if section["provider"] == "same":
        return resolve("llm", cfg) if role == "vision" else None
    if section["provider"] not in ("bedrock", "openai") or not section["model"]:
        return None
    out = {"role": role, "provider": section["provider"], "model": section["model"]}
    if section["provider"] == "bedrock":
        out.update(region=section["region"] or effective_region(cfg), credentials=bedrock_credentials(cfg))
    else:
        out.update(base_url=section["base_url"] or effective_base_url(cfg), internal=effective_internal(cfg), api_key=api_key(cfg)[0])
    return out


def public(cfg: dict | None = None) -> dict:
    """The settings as the browser sees them: no secret values."""
    cfg = cfg or load()
    bedrock, openai = cfg["bedrock"], cfg["openai"]
    return {
        "bedrock": {
            "region": bedrock["region"], "effective_region": effective_region(cfg),
            "access_key_id_set": bool(bedrock["access_key_id"]), "secret_access_key_set": bool(bedrock["secret_access_key"]),
            "session_token_set": bool(bedrock["session_token"]), "credential_source": "saved" if bedrock["access_key_id"] else "default",
        },
        "openai": {
            "base_url": openai["base_url"], "effective_base_url": effective_base_url(cfg), "internal": bool(openai["internal"]),
            "internal_from_environment": env_flag("LLM_INTERNAL"), "api_key_set": bool(openai["api_key"]), "api_key_source": api_key(cfg)[1],
        },
        **{role: {key: _role(cfg, role).get(key, "") for key in (*_USE, "from_environment")} for role in ROLES},
        "features": [{"feature": key, **info} for key, info in FEATURES.items()],
    }


def status() -> dict:
    """What any signed-in user may know: which roles and features have a model. No addresses or credentials."""
    cfg = load()
    roles = {role: resolve(role, cfg) for role in ROLES}
    return {
        "available": any(roles.values()),
        "roles": {role: {"enabled": bool(found), "model": found["model"] if found else ""} for role, found in roles.items()},
        "purposes": {key: {"label": info["label"], "enabled": bool(roles[info["role"]]), "model": roles[info["role"]]["model"] if roles[info["role"]] else "",
                           "sends": info["sends"]} for key, info in FEATURES.items()},
    }
