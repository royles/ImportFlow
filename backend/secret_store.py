"""Encryption at rest for the secrets saved in the data directory (API keys, passwords, tokens).

Pasting a secret into the app just works: nothing is configured first. Saved secrets are
encrypted with AES-256-GCM, each bound to its own field, and are never returned by the API.

The encryption key comes from `IMPORTFLOW_SECRET_KEY` (32+ characters, an application or
project environment variable) when it is set, which keeps the key outside the project. When
it is not set, a random key is created on first use and kept in `secret.key` in the data
directory (owner-only permissions). That protects the catalog database on its own (a copy,
a backup, an export) but not against someone who can read the whole data directory, and on
Cloudera AI every member of the project runs as the same Unix user. Set the environment
variable when that matters. If both exist, the variable is used to save and either key can
read, so a key can be added later without losing what was saved.
"""

import base64
import logging
import os
from functools import lru_cache
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from backend.errors import BadRequest
from backend.settings import data_dir

KEY_ENV = "IMPORTFLOW_SECRET_KEY"
KEY_FILE = "secret.key"
MIN_KEY_LENGTH = 32
SEALED = "enc:v1:"

log = logging.getLogger("importflow")
_warned: set[str] = set()


def on_cai() -> bool:
    return bool(os.environ.get("CDSW_APP_PORT", "").strip() or os.environ.get("CDSW_PROJECT_ID", "").strip())


def _raw_key() -> str:
    return os.environ.get(KEY_ENV, "").strip()


def key_problem() -> str:
    """Why the key in the environment cannot be used, or "" when it is fine or unset."""
    raw = _raw_key()
    if raw and len(raw) < MIN_KEY_LENGTH:
        return f"{KEY_ENV} must be at least {MIN_KEY_LENGTH} characters. Make it longer, or unset it to use the key kept in the data directory."
    return ""


def _key_path() -> Path:
    return data_dir() / KEY_FILE


def _file_key(create: bool) -> str:
    path = _key_path()
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        pass
    except OSError:
        raise BadRequest(f"The key file {path} cannot be read, so secrets cannot be saved.") from None
    if not create:
        return ""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_text().strip()
    except OSError:
        raise BadRequest(f"The data directory is not writable, so the key that encrypts saved secrets cannot be created. Set {KEY_ENV} instead.") from None
    with os.fdopen(fd, "w") as handle:
        handle.write(base64.urlsafe_b64encode(os.urandom(48)).decode())
    return path.read_text().strip()


def _keys(create: bool = False) -> list[str]:
    """The keys that may be used, the one to save with first."""
    if key_problem():
        raise BadRequest(key_problem())
    keys = [_raw_key()] if _raw_key() else []
    stored = _file_key(create=create and not keys)
    if stored and stored not in keys:
        keys.append(stored)
    return keys


@lru_cache(maxsize=8)
def _aead(raw: str) -> AESGCM:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"importflow saved secrets v1").derive(raw.encode())
    return AESGCM(key)


def enabled() -> bool:
    return True


def is_sealed(value) -> bool:
    return isinstance(value, str) and value.startswith(SEALED)


def seal(value: str, context: str) -> str:
    """`value` as it should be written to disk. `context` names the field, so a value cannot be moved to another."""
    value = str(value or "")
    if not value or is_sealed(value):
        return value
    nonce = os.urandom(12)
    return SEALED + base64.urlsafe_b64encode(nonce + _aead(_keys(create=True)[0]).encrypt(nonce, value.encode(), context.encode())).decode()


def unseal(value, context: str) -> str:
    """The secret in a value read from disk. "" when it cannot be decrypted with a current key."""
    if not is_sealed(value):
        return str(value or "")
    try:
        keys = _keys()
        blob = base64.urlsafe_b64decode(value[len(SEALED):].encode())
    except (BadRequest, ValueError):
        keys, blob = [], b""
    for raw in keys:
        try:
            return _aead(raw).decrypt(blob[:12], blob[12:], context.encode()).decode()
        except (InvalidTag, ValueError):
            continue
    _warn_once(context, f"{context} could not be decrypted: it was saved with a key this application no longer has ({KEY_ENV} or {KEY_FILE}). Enter it again to replace it.")
    return ""


def needs_reseal(values) -> bool:
    """Whether any of these stored values is plain text that a key could encrypt."""
    return any(value and not is_sealed(value) for value in values)


def startup_warning() -> str:
    """A message for the log when the key in the environment is unusable, else ""."""
    return key_problem()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        log.warning(message)
