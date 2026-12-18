"""Encryption at rest for the connection secrets saved in the data directory.

On Cloudera AI every session, job and application in a project runs as the same
Unix user, so file permissions do not keep saved keys from other project members.
With `IMPORTFLOW_SECRET_KEY` set (an application or project environment variable),
saved secrets are encrypted with AES-256-GCM, so a copy of `data/` alone is not
enough to read them. Values saved before the key was set are read as they are and
encrypted again at the next start.

Without the key, saving a secret on Cloudera AI is refused unless
`IMPORTFLOW_ALLOW_PLAINTEXT_SECRETS=1`; elsewhere (local development) it is stored as
plain text with owner-only permissions.
"""

import base64
import logging
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from backend.errors import BadRequest

KEY_ENV = "IMPORTFLOW_SECRET_KEY"
PLAINTEXT_ENV = "IMPORTFLOW_ALLOW_PLAINTEXT_SECRETS"
MIN_KEY_LENGTH = 32
SEALED = "enc:v1:"

log = logging.getLogger("importflow")
_warned: set[str] = set()


def on_cai() -> bool:
    return bool(os.environ.get("CDSW_APP_PORT", "").strip() or os.environ.get("CDSW_PROJECT_ID", "").strip())


def _raw_key() -> str:
    return os.environ.get(KEY_ENV, "").strip()


def key_problem() -> str:
    """Why the configured key cannot be used, or "" when it is fine or unset."""
    raw = _raw_key()
    if raw and len(raw) < MIN_KEY_LENGTH:
        return f"{KEY_ENV} must be at least {MIN_KEY_LENGTH} characters."
    return ""


def enabled() -> bool:
    return bool(_raw_key()) and not key_problem()


def _aead() -> AESGCM:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"importflow saved secrets v1").derive(_raw_key().encode())
    return AESGCM(key)


def _plaintext_allowed() -> bool:
    return not on_cai() or os.environ.get(PLAINTEXT_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def is_sealed(value) -> bool:
    return isinstance(value, str) and value.startswith(SEALED)


def seal(value: str, context: str) -> str:
    """`value` as it should be written to disk. `context` names the field, so a value cannot be moved to another."""
    value = str(value or "")
    if not value or is_sealed(value):
        return value
    if key_problem():
        raise BadRequest(key_problem())
    if enabled():
        nonce = os.urandom(12)
        return SEALED + base64.urlsafe_b64encode(nonce + _aead().encrypt(nonce, value.encode(), context.encode())).decode()
    if not _plaintext_allowed():
        raise BadRequest(
            f"Set {KEY_ENV} (at least {MIN_KEY_LENGTH} random characters) in the application's environment so saved "
            "secrets are encrypted, then restart. Or keep the credential in an environment variable and name it on the connection instead."
        )
    return value


def unseal(value, context: str) -> str:
    """The secret in a value read from disk. "" when it cannot be decrypted with the current key."""
    if not is_sealed(value):
        return str(value or "")
    if not enabled():
        _warn_once(context, f"{context} is encrypted but {KEY_ENV} is not set or is invalid, so it is ignored.")
        return ""
    try:
        blob = base64.urlsafe_b64decode(value[len(SEALED):].encode())
        return _aead().decrypt(blob[:12], blob[12:], context.encode()).decode()
    except (InvalidTag, ValueError):
        _warn_once(context, f"{context} could not be decrypted with {KEY_ENV}; it was saved with another key and is ignored.")
        return ""


def needs_reseal(values) -> bool:
    """Whether any of these stored values is plain text that the current key could encrypt."""
    return enabled() and any(value and not is_sealed(value) for value in values)


def startup_warning() -> str:
    """A message for the log when saved secrets are not protected on Cloudera AI, else ""."""
    if key_problem():
        return key_problem()
    if on_cai() and not enabled():
        if _plaintext_allowed():
            return f"{KEY_ENV} is not set and {PLAINTEXT_ENV} is on, so saved secrets are stored as plain text in the project."
        return (
            f"{KEY_ENV} is not set, so secrets cannot be saved from the app. Set it to encrypt saved secrets, "
            "or name environment variables on connections instead."
        )
    return ""


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        log.warning(message)
