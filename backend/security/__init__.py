"""Sign-in and access control for the three ways into the app.

- UX (people): user name and password, then an HttpOnly session cookie and a CSRF token.
- REST API (automation): `Authorization: Bearer` with a token whose audience is `api`.
- MCP (agents): `Authorization: Bearer` with a token whose audience is `mcp`, from a
  personal token or the built-in OAuth 2.1 authorization server (see `oauth.py`).

Each user has roles: `ux`, `api` and `mcp` say which surfaces they may use, and
`admin` allows the settings pages and user management. Every request runs with a
`Principal`, which the rest of the app reads with `current()`, for example to record
who uploaded a dataset or to filter the catalog to what the caller may see.

Set `<PREFIX>_AUTH=off` to turn it all off, for local development only.
"""

import contextvars
import hmac
import logging
import os
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path

from backend.errors import BadRequest, Forbidden
from backend.security import store
from backend.security.config import APP, PREFIX
from backend.settings import data_dir

log = logging.getLogger(APP.lower())


@dataclass(frozen=True)
class Principal:
    username: str
    roles: frozenset
    surface: str  # ux, api or mcp
    method: str  # session, token, oauth or none
    client_id: str = ""

    @property
    def is_admin(self) -> bool:
        return "admin" in self.roles

    def public(self) -> dict:
        return {"username": self.username, "roles": sorted(self.roles), "surface": self.surface, "method": self.method}


_current: contextvars.ContextVar[Principal | None] = contextvars.ContextVar("principal", default=None)


def env(name: str, default: str = "") -> str:
    return os.environ.get(f"{PREFIX}_{name}", default).strip()


def enabled() -> bool:
    return env("AUTH", "on").lower() not in ("off", "0", "false", "no")


def session_hours() -> int:
    try:
        return max(1, min(int(env("SESSION_HOURS", "12")), 24 * 30))
    except ValueError:
        return 12


def current() -> Principal | None:
    return _current.get()


def current_user() -> str:
    """The signed-in user name, or "" when sign-in is off or outside a request."""
    principal = _current.get()
    return principal.username if principal else ""


def set_current(principal: Principal | None):
    return _current.set(principal)


def reset_current(token) -> None:
    _current.reset(token)


def can_see(owner: str | None) -> bool:
    """Whether the current caller may see a record owned by `owner`.

    Background work (no principal), sign-in turned off, admins, and records made
    before sign-in existed (no owner) are allowed.
    """
    principal = _current.get()
    if principal is None or not principal.username or principal.is_admin or not owner:
        return True
    return owner == principal.username


# --- owned, shareable items (datasets, documents) ------------------------------------
#
# Each item has an `owner` and a `visibility`. Private items are seen by their owner and
# admins; public items are seen and used by everyone, but changed only by the owner or an
# admin. The SQL helpers put the same rule into every query, so the store itself never
# returns or changes a row the caller may not see.

PRIVATE, PUBLIC = "private", "public"
VISIBILITIES = (PRIVATE, PUBLIC)


def is_admin() -> bool:
    """An admin, or a trusted caller: sign-in turned off, or background work with no user."""
    principal = _current.get()
    return principal is None or not principal.username or principal.is_admin


def admin_name() -> str:
    """The first admin's user name, which owns items made before ownership existed."""
    return env("ADMIN_USER", "admin") or "admin"


def new_owner() -> str:
    return current_user() or admin_name()


def check_visibility(value, default: str = "") -> str:
    """`private` or `public`. Without a value: private for a signed-in user, public with sign-in off."""
    text = str(value or "").strip().lower() or default or (PRIVATE if current_user() else PUBLIC)
    if text not in VISIBILITIES:
        raise BadRequest("visibility must be private or public.")
    return text


def owns(owner: str) -> bool:
    """Whether the caller may change an item: its owner, or an admin."""
    return is_admin() or bool(owner) and owner == current_user()


def can_use(owner: str, visibility: str) -> bool:
    """Whether the caller may see and use an item: public, theirs, or any for an admin."""
    return visibility == PUBLIC or owns(owner)


def visible_sql(alias: str = "") -> tuple[str, tuple]:
    """A WHERE condition for rows the caller may see, with its parameters."""
    if is_admin():
        return "1 = 1", ()
    prefix = f"{alias}." if alias else ""
    return f"({prefix}owner = ? OR {prefix}visibility = '{PUBLIC}')", (current_user(),)


def owned_sql(alias: str = "") -> tuple[str, tuple]:
    """A WHERE condition for rows the caller may change, with its parameters."""
    if is_admin():
        return "1 = 1", ()
    prefix = f"{alias}." if alias else ""
    return f"{prefix}owner = ?", (current_user(),)


def user_is_admin(username: str) -> bool:
    """Whether a stored user is an active admin. With sign-in off everyone counts as one."""
    if not enabled():
        return True
    user = store.get_user(username)
    return bool(user) and not user["disabled"] and "admin" in user["roles"].split(",")


def check_new_owner(username) -> str:
    """Hand an item to another user. Only an admin may, and only to an existing user."""
    name = str(username or "").strip()
    if not is_admin():
        raise Forbidden("Only an admin can change the owner.")
    if not name:
        raise BadRequest("Enter the new owner's user name.")
    if enabled() and store.get_user(name) is None:
        raise BadRequest(f"There is no user named {name!r}.")
    return name


# --- trusted proxy sign-in -----------------------------------------------------------------------

_DEFAULT_SECRET_HEADER = f"X-{APP}-Proxy-Secret"
MIN_PROXY_SECRET = 32
_warned: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        log.warning(message)


def trusted_identity(headers: dict) -> str:
    """The user name a trusted reverse proxy vouches for, or "".

    The header is believed only when the request also carries the shared secret
    that the proxy adds (<PREFIX>_TRUSTED_PROXY_SECRET), so a client cannot sign in
    by sending the header itself. `headers` has lower-case names.
    """
    header = env("TRUSTED_USER_HEADER").lower()
    if not header:
        return ""
    if env("TRUSTED_USER_HEADER_OPT_IN").lower() not in ("1", "yes", "true", "on"):
        _warn_once(
            "opt-in",
            f"{PREFIX}_TRUSTED_USER_HEADER is set but proxy sign-in stays off until {PREFIX}_TRUSTED_USER_HEADER_OPT_IN=yes. "
            "Set that only when every request comes through a proxy that signs people in and overwrites the header.",
        )
        return ""
    secret = env("TRUSTED_PROXY_SECRET")
    if len(secret) < MIN_PROXY_SECRET:
        _warn_once(
            "proxy-secret",
            f"{PREFIX}_TRUSTED_USER_HEADER is set but {PREFIX}_TRUSTED_PROXY_SECRET is missing or shorter than "
            f"{MIN_PROXY_SECRET} characters, so proxy sign-in is off.",
        )
        return ""
    secret_header = (env("TRUSTED_PROXY_SECRET_HEADER") or _DEFAULT_SECRET_HEADER).lower()
    if not hmac.compare_digest(headers.get(secret_header, "").encode(), secret.encode()):
        return ""
    return headers.get(header, "").strip()


def trusted_roles() -> list[str]:
    """Roles for users the proxy signs in for the first time. Never admin: an admin grants that on the Access page."""
    roles = [role.strip().lower() for role in (env("TRUSTED_USER_ROLES", "ux") or "ux").split(",") if role.strip()]
    if "admin" in roles:
        _warn_once("proxy-admin", f"{PREFIX}_TRUSTED_USER_ROLES may not include admin; it was left out.")
    roles = [role for role in roles if role != "admin"]
    return roles or ["ux"]


# --- the first admin ---------------------------------------------------------------------------

_bootstrap_lock = threading.Lock()
INITIAL_PASSWORD_FILE = "initial-admin-password.txt"


def _announce(message: str, level: int = logging.WARNING) -> None:
    print(f"{APP}: {message}", flush=True)
    log.log(level, message)


def initial_password_path() -> Path:
    return data_dir() / INITIAL_PASSWORD_FILE


def _write_initial_password(username: str, password: str) -> Path:
    path = initial_password_path()
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(
            f"{APP} first admin, for one sign-in only. You will be asked to choose a new password,\n"
            f"and this file is deleted when you do.\n\nuser name: {username}\npassword: {password}\n"
        )
    return path


def forget_initial_password() -> None:
    initial_password_path().unlink(missing_ok=True)


def bootstrap() -> None:
    """Create the first admin when there are no users yet: at startup, and again at sign-in
    if the user store was emptied or deleted while the app was running.

    The generated password is never logged. It goes to a file only the app's user can
    read, and the admin must choose a new one at the first sign-in.
    """
    if not enabled():
        return
    with _bootstrap_lock:
        if store.count_users():
            return
        username = admin_name()
        password = env("ADMIN_PASSWORD")
        generated = not password
        if not generated and len(password) < store.MIN_PASSWORD:
            _announce(
                f"could not create the first admin user {username!r}: {PREFIX}_ADMIN_PASSWORD is shorter than "
                f"{store.MIN_PASSWORD} characters. Set a longer one, or leave it blank for a one-time password, and restart.",
                logging.ERROR,
            )
            return
        path = None
        try:
            if generated:
                password = secrets.token_urlsafe(18)
                path = _write_initial_password(username, password)
            store.create_user(username, password, ["admin", "ux", "api", "mcp"], must_change_password=generated)
        except (BadRequest, OSError) as exc:
            if path is not None:
                forget_initial_password()
            _announce(f"could not create the first admin user {username!r} from {PREFIX}_ADMIN_USER: {exc}", logging.ERROR)
            return
    if generated:
        _announce(
            f"created the first admin user {username!r}. Its one-time password is in {path}, readable by the app's user only. "
            f"Sign in with it and choose a new password, or set {PREFIX}_ADMIN_PASSWORD before the first start."
        )
    else:
        _announce(f"created the first admin user {username!r} with the password in {PREFIX}_ADMIN_PASSWORD.", logging.INFO)
