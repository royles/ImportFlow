"""Sign-in, users and personal tokens under /api/auth."""

import ipaddress
import threading
import time
from collections import OrderedDict

from fastapi import APIRouter, HTTPException, Request, Response

from backend import security
from backend.errors import BadRequest, NotFound
from backend.security import store
from backend.security.middleware import SESSION_COOKIE, cookies_of, headers_of, is_https

router = APIRouter()

MAX_KEYS = 10_000


class _Window:
    """Failed sign-ins per key in a sliding window. Holds at most MAX_KEYS keys, dropping the oldest."""

    def __init__(self, limit: int, window: int):
        self.limit, self.window = limit, window
        self.failures: OrderedDict[str, list[float]] = OrderedDict()
        self.lock = threading.Lock()

    def blocked(self, key: str) -> bool:
        with self.lock:
            recent = [t for t in self.failures.get(key, []) if time.monotonic() - t < self.window]
            if recent:
                self.failures[key] = recent
            else:
                self.failures.pop(key, None)
            return len(recent) >= self.limit

    def fail(self, key: str) -> None:
        with self.lock:
            self.failures.setdefault(key, []).append(time.monotonic())
            self.failures.move_to_end(key)
            while len(self.failures) > MAX_KEYS:
                self.failures.popitem(last=False)

    def clear(self, key: str) -> None:
        with self.lock:
            self.failures.pop(key, None)


class _Backoff:
    """Exponential backoff per key: after `free` failures, each attempt waits twice as long, up to `cap` seconds."""

    def __init__(self, free: int, base: float, cap: float):
        self.free, self.base, self.cap = free, base, cap
        self.state: OrderedDict[str, tuple[int, float]] = OrderedDict()
        self.lock = threading.Lock()

    def _delay(self, count: int) -> float:
        return 0.0 if count < self.free else min(self.base * 2 ** (count - self.free), self.cap)

    def blocked(self, key: str) -> bool:
        with self.lock:
            count, last = self.state.get(key, (0, 0.0))
            return time.monotonic() - last < self._delay(count)

    def fail(self, key: str) -> None:
        with self.lock:
            count, last = self.state.get(key, (0, 0.0))
            if time.monotonic() - last > self.cap * 2:
                count = 0
            self.state[key] = (count + 1, time.monotonic())
            self.state.move_to_end(key)
            while len(self.state) > MAX_KEYS:
                self.state.popitem(last=False)

    def clear(self, key: str) -> None:
        with self.lock:
            self.state.pop(key, None)


class _KnownAddresses:
    """Addresses each user has signed in from, so a flood of failures elsewhere does not lock them out."""

    def __init__(self, per_user: int = 20):
        self.per_user = per_user
        self.seen: OrderedDict[str, list[str]] = OrderedDict()
        self.lock = threading.Lock()

    def add(self, user: str, address: str) -> None:
        with self.lock:
            items = [item for item in self.seen.pop(user, []) if item != address]
            self.seen[user] = [*items, address][-self.per_user:]
            while len(self.seen) > MAX_KEYS:
                self.seen.popitem(last=False)

    def has(self, user: str, address: str) -> bool:
        with self.lock:
            return address in self.seen.get(user, [])


# A user name and address pair backs off quickly; one address is capped across all names; one
# name is capped across all addresses, except from addresses it has signed in from before.
_by_pair = _Backoff(free=5, base=1.0, cap=900.0)
_by_address = _Window(50, 900)
_by_user = _Window(100, 900)
_known = _KnownAddresses()


def check_credentials(username: str, password: str, address: str) -> dict:
    """The user for a name and password, slowed down after repeated failures."""
    name = username.strip().lower()
    pair, ip_key = f"{name}|{address}", f"ip:{address}"
    if _by_pair.blocked(pair) or _by_address.blocked(ip_key) or (_by_user.blocked(name) and not _known.has(name, address)):
        raise BadRequest("Too many failed sign-ins. Wait a few minutes and try again.")
    security.bootstrap()
    if not store.count_users():
        raise BadRequest("There are no users yet and the first admin could not be created. See the application log for the reason.")
    user = store.authenticate(username, password)
    if user is None:
        _by_pair.fail(pair)
        _by_address.fail(ip_key)
        _by_user.fail(name)
        raise BadRequest("The user name or password is wrong, or the account is disabled.")
    _by_pair.clear(pair)
    _known.add(name, address)
    return user


def _forwarded_hops() -> int:
    try:
        return max(0, min(int(security.env("FORWARDED_HOPS", "1")), 10))
    except ValueError:
        return 1


def _is_proxy(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def client_address(request: Request) -> str:
    """The caller's address. Behind a proxy on loopback or a private network (as on Cloudera AI), the
    address that proxy added to X-Forwarded-For, counted from the right; anything further left is
    whatever the client sent and is not trusted."""
    peer = request.client.host if request.client else ""
    hops = _forwarded_hops()
    if hops and _is_proxy(peer):
        chain = [part.strip() for value in request.headers.getlist("x-forwarded-for") for part in value.split(",") if part.strip()]
        if len(chain) >= hops:
            return chain[-hops]
    return peer


def _call(func):
    try:
        return func()
    except BadRequest as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _principal() -> security.Principal:
    principal = security.current()
    if principal is None or not principal.username:
        raise HTTPException(status_code=400, detail="Sign-in is turned off, so there are no users or tokens.")
    return principal


def _session_reply(user: dict, csrf: str, method: str) -> dict:
    return {"auth": True, "user": {**store.public_user(user), "method": method}, "csrf": csrf}


def _set_cookie(request: Request, response: Response, session_id: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, session_id, max_age=security.session_hours() * 3600, httponly=True, samesite="lax", path="/",
        secure=is_https(headers_of(request.scope), request.url.scheme),
    )


def _proxy_user(name: str) -> dict:
    """The local user for a name the trusted proxy vouches for, created on first visit. Never a password account."""
    user = store.get_user(name)
    if user is None:
        _call(lambda: store.create_user(name, None, security.trusted_roles(), auth_source="header"))
        user = store.get_user(name)
    if user["auth_source"] != "header":
        raise HTTPException(status_code=403, detail=f"{name} is a password account here, so the proxy cannot sign in as it.")
    return user


@router.get("/api/auth/session")
def session(request: Request, response: Response) -> dict:
    """Who is signed in. With a trusted proxy header set, a session is made for that user."""
    if not security.enabled():
        return {"auth": False, "user": {"username": "", "roles": list(store.ROLES), "method": "none"}, "csrf": ""}
    headers = headers_of(request.scope)
    session_id = cookies_of(headers).get(SESSION_COOKIE, "")
    current = store.get_session(session_id)
    if current is not None and current["method"] == "header" and security.trusted_identity(headers) != current["username"]:
        store.delete_session(session_id)
        current = None
    if current is not None:
        return _session_reply(store.get_user(current["username"]), current["csrf"], current["method"])
    name = security.trusted_identity(headers)
    if name:
        user = _proxy_user(name)
        if not user["disabled"] and "ux" in user["roles"].split(","):
            session_id, csrf = store.create_session(user["username"], "header", security.session_hours())
            _set_cookie(request, response, session_id)
            return _session_reply(user, csrf, "header")
    return {"auth": True, "user": None, "csrf": "", "password_sign_in": True}


@router.post("/api/auth/login")
def login(payload: dict, request: Request, response: Response) -> dict:
    if not security.enabled():
        raise HTTPException(status_code=400, detail="Sign-in is turned off.")
    user = _call(lambda: check_credentials(str(payload.get("username") or ""), str(payload.get("password") or ""), client_address(request)))
    if "ux" not in user["roles"].split(","):
        raise HTTPException(status_code=403, detail="This account is not allowed to use the web app.")
    session_id, csrf = store.create_session(user["username"], "password", security.session_hours())
    _set_cookie(request, response, session_id)
    return _session_reply(user, csrf, "password")


@router.post("/api/auth/logout", status_code=204)
def logout(request: Request, response: Response) -> None:
    session_id = cookies_of(headers_of(request.scope)).get(SESSION_COOKIE, "")
    if session_id:
        store.delete_session(session_id)
    response.delete_cookie(SESSION_COOKIE, path="/")


@router.post("/api/auth/password")
def change_password(payload: dict, request: Request) -> dict:
    """Change your own password. Your personal tokens are revoked too unless `keep_tokens` is true."""
    principal = _principal()
    user = _call(lambda: check_credentials(principal.username, str(payload.get("current") or ""), client_address(request)))
    changes = {"password": str(payload.get("new") or ""), "keep_tokens": bool(payload.get("keep_tokens"))}
    if not changes["password"]:
        raise HTTPException(status_code=400, detail="Enter a new password.")
    updated = _call(lambda: store.update_user(principal.username, changes))
    if user["must_change_password"]:
        security.forget_initial_password()
    return updated


# --- users (admin) ---------------------------------------------------------------------------

@router.get("/api/auth/users")
def list_users() -> dict:
    return {"users": store.list_users(), "roles": list(store.ROLES)}


@router.post("/api/auth/users", status_code=201)
def create_user(payload: dict) -> dict:
    password = str(payload.get("password") or "") or None
    return _call(lambda: store.create_user(str(payload.get("username") or ""), password, payload.get("roles") or []))


def _admins_left_without(username: str) -> int:
    return sum(1 for user in store.list_users() if "admin" in user["roles"] and not user["disabled"] and user["username"] != username)


@router.patch("/api/auth/users/{username}")
def update_user(username: str, payload: dict) -> dict:
    principal = _principal()
    losing_admin = ("roles" in payload and "admin" not in (payload.get("roles") or [])) or bool(payload.get("disabled"))
    if losing_admin and username == principal.username:
        raise HTTPException(status_code=400, detail="You cannot remove your own admin role or disable yourself.")
    if losing_admin and not _admins_left_without(username):
        raise HTTPException(status_code=400, detail="Keep at least one active admin.")
    before = store.get_user(username)
    updated = _call(lambda: store.update_user(username, payload))
    if before and before["must_change_password"] and payload.get("password"):
        security.forget_initial_password()
    return updated


@router.delete("/api/auth/users/{username}", status_code=204)
def delete_user(username: str) -> None:
    if username == _principal().username:
        raise HTTPException(status_code=400, detail="You cannot delete yourself.")
    if not _admins_left_without(username):
        raise HTTPException(status_code=400, detail="Keep at least one active admin.")
    _call(lambda: store.delete_user(username))


# --- personal tokens -------------------------------------------------------------------------

@router.get("/api/auth/tokens")
def list_tokens(all: bool = False) -> dict:
    principal = _principal()
    return {"tokens": store.list_tokens(None if all and principal.is_admin else principal.username)}


@router.post("/api/auth/tokens", status_code=201)
def create_token(payload: dict) -> dict:
    """A token for the REST API, MCP, or both, acting as the caller or, for an admin, as `username`. It is shown once."""
    principal = _principal()
    owner = str(payload.get("username") or "").strip() or principal.username
    if owner != principal.username and not principal.is_admin:
        raise HTTPException(status_code=403, detail="Only an admin can make tokens for another user.")
    user = store.get_user(owner)
    if user is None or user["disabled"]:
        raise HTTPException(status_code=404, detail="No such active user.")
    roles = set(user["roles"].split(","))
    audience = payload.get("audience") or ["mcp"]
    audience = [audience] if isinstance(audience, str) else list(audience)
    missing = [item for item in audience if item not in roles]
    if missing:
        raise HTTPException(status_code=403, detail=f"{owner} does not have the {missing[0]} role, so cannot have a token for it.")
    try:
        days = max(1, min(int(payload.get("days") or 90), 365))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="days must be a whole number from 1 to 365.") from None
    name = str(payload.get("name") or "").strip() or "Personal token"
    token, record = _call(lambda: store.issue_token("pat", owner, audience, days * 86400, name))
    return {"token": token, **record}


@router.delete("/api/auth/tokens/{token_id}", status_code=204)
def revoke_token(token_id: str) -> None:
    principal = _principal()
    row = store.get_token_by_id(token_id)
    if row is None or (row["username"] != principal.username and not principal.is_admin):
        raise HTTPException(status_code=404, detail="No such token.")
    store.revoke_token(token_id)
