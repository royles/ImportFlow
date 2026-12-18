"""Named connections: lakehouses (object stores plus an Iceberg catalog) and warehouses (CDW).

A lakehouse connection is an object store (local folder, S3 or an S3-compatible store; ADLS
and GCS are recognised but not implemented yet) with an optional Iceberg catalog. A warehouse
connection is a Cloudera Data Warehouse (Impala or Hive) that points at a lakehouse connection
for its storage. Two built-in connections, `local` and `local-warehouse`, keep everything under
the data directory, so ImportFlow works with no setup.

Only admins manage connections. Secrets are sealed with `secret_store` (AES-256-GCM when
IMPORTFLOW_SECRET_KEY is set) and are never returned: the API only says whether each is set.
"""

import re

from backend import audit, db, netguard, secret_store
from backend.errors import BadRequest, NotFound
from backend.settings import sub_dir
from backend.storage import cdw, iceberg, s3
from backend.storage.objects import LocalStore, StubStore

LOCAL_LAKEHOUSE, LOCAL_WAREHOUSE = "local", "local-warehouse"
ROLES = ("lakehouse", "warehouse")
TYPES = {"lakehouse": ("local", "s3", "adls", "gcs"), "warehouse": ("local", "impala", "hive")}
SECRETS = {
    "s3": ("access_key_id", "secret_access_key", "session_token", "catalog_token", "catalog_credential"),
    "adls": ("account_key", "sas_token", "client_secret", "catalog_token"),
    "gcs": ("service_account_json", "catalog_token"),
    "impala": ("password", "token"),
    "hive": ("password", "token"),
    "local": ("catalog_token", "catalog_credential"),
}
STUBS = {
    "adls": "ADLS Gen2 support (pyarrow AzureFileSystem) is planned; the account and container are saved now and will be used then.",
    "gcs": "Point an S3 connection at storage.googleapis.com with HMAC keys (preset aws-s3, path-style) to use GCS today.",
}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
_BUCKET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,254}$")
_PREFIX = re.compile(r"^[A-Za-z0-9._/=-]{0,200}$")


def ensure_builtins() -> None:
    with db.connect() as conn:
        for cid, role, kind, storage in ((LOCAL_LAKEHOUSE, "lakehouse", "local", ""), (LOCAL_WAREHOUSE, "warehouse", "local", LOCAL_LAKEHOUSE)):
            if conn.execute("SELECT 1 FROM connections WHERE id = ?", (cid,)).fetchone() is None:
                name = "Local lakehouse" if role == "lakehouse" else "Local warehouse (DuckDB over Iceberg)"
                conn.execute(
                    "INSERT INTO connections (id, name, role, type, config, storage_id, created_at, updated_at) VALUES (?, ?, ?, ?, '{}', ?, ?, ?)",
                    (cid, name, role, kind, storage, db.now(), db.now()),
                )


def _context(cid: str, name: str) -> str:
    return f"connection:{cid}:{name}"


def _load(conn, cid: str) -> dict:
    found = db.row(conn, "SELECT * FROM connections WHERE id = ? OR name = ?", (cid, cid))
    if found is None:
        raise NotFound("There is no connection with that id.")
    return found


def secrets_of(record: dict) -> dict:
    sealed = db.loads(record["secrets"], {})
    return {name: secret_store.unseal(value, _context(record["id"], name)) for name, value in sealed.items()}


def public(record: dict) -> dict:
    sealed = db.loads(record["secrets"], {})
    names = SECRETS.get(record["type"], ())
    return {
        "id": record["id"], "name": record["name"], "role": record["role"], "type": record["type"],
        "config": db.loads(record["config"], {}), "secrets_set": {name: bool(sealed.get(name)) for name in names},
        "storage_id": record["storage_id"], "is_default": bool(record["is_default"]), "disabled": bool(record["disabled"]),
        "builtin": record["id"] in (LOCAL_LAKEHOUSE, LOCAL_WAREHOUSE), "last_test": db.loads(record["last_test"], {}),
        "created_at": record["created_at"], "updated_at": record["updated_at"],
    }


def list_connections(role: str = "") -> list[dict]:
    ensure_builtins()
    with db.connect() as conn:
        items = db.rows(conn, "SELECT * FROM connections" + (" WHERE role = ?" if role else "") + " ORDER BY role, name", (role,) if role else ())
    return [public(item) for item in items]


def choices() -> dict:
    """Enabled connections any user may pick as an upload target: names and types only."""
    ensure_builtins()
    with db.connect() as conn:
        items = db.rows(conn, "SELECT id, name, role, type, is_default FROM connections WHERE disabled = 0 ORDER BY name")
    out = {"lakehouse": [], "warehouse": []}
    for item in items:
        out[item["role"]].append({"id": item["id"], "name": item["name"], "type": item["type"], "is_default": bool(item["is_default"])})
    out["defaults"] = {role: default_id(role) for role in ROLES}
    return out


def get(cid: str) -> dict:
    ensure_builtins()
    with db.connect() as conn:
        return public(_load(conn, cid))


def record(cid: str) -> dict:
    ensure_builtins()
    with db.connect() as conn:
        return _load(conn, cid)


def default_id(role: str) -> str:
    ensure_builtins()
    with db.connect() as conn:
        found = conn.execute("SELECT id FROM connections WHERE role = ? AND is_default = 1 AND disabled = 0", (role,)).fetchone()
    return found[0] if found else (LOCAL_LAKEHOUSE if role == "lakehouse" else LOCAL_WAREHOUSE)


def usable(cid: str, role: str) -> dict:
    """An enabled connection of `role`, by id or name; the default when `cid` is blank."""
    found = record(cid or default_id(role))
    if found["role"] != role:
        raise BadRequest(f"{found['name']} is a {found['role']} connection, not a {role}.")
    if found["disabled"]:
        raise BadRequest(f"The connection {found['name']} is disabled.")
    return found


def usable_any(cid: str) -> dict:
    found = record(cid)
    if found["disabled"]:
        raise BadRequest(f"The connection {found['name']} is disabled.")
    return found


# --- validation ------------------------------------------------------------------------------

def _bool(value, default: bool) -> bool:
    return default if value is None else bool(value)


def _int(value, default: int, low: int, high: int, label: str) -> int:
    try:
        number = int(value if value not in (None, "") else default)
    except (TypeError, ValueError):
        raise BadRequest(f"{label} must be a whole number.") from None
    if not low <= number <= high:
        raise BadRequest(f"{label} must be from {low} to {high}.")
    return number


def _catalog(raw: dict | None, internal: bool) -> dict:
    raw = dict(raw or {})
    kind = raw.get("type") or "sql"
    if kind not in iceberg.CATALOG_TYPES:
        raise BadRequest(f"The Iceberg catalog type must be one of {', '.join(iceberg.CATALOG_TYPES)}.")
    out = {"type": kind, "namespace": str(raw.get("namespace") or "importflow")}
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", out["namespace"]):
        raise BadRequest("The Iceberg namespace must be a plain name.")
    uri = str(raw.get("uri") or "").strip()
    if kind == "sql" and uri:
        if not uri.startswith(("postgresql://", "postgresql+psycopg2://", "mysql+pymysql://")):
            raise BadRequest("A SQL catalog URI must be blank (local SQLite) or a PostgreSQL or MySQL URL.")
        host = re.sub(r"^[a-z0-9+]+://([^@/]*@)?", "", uri).split("/")[0]
        netguard.check_host(host.split(":")[0], int(host.split(":")[1]) if ":" in host else 5432, internal)
        out["uri"] = uri
    elif kind == "rest":
        out["uri"] = netguard.check_url(uri, internal)
    elif kind == "hive":
        out["uri"] = netguard.check_url(uri, internal, schemes=("thrift",))
    elif kind == "glue":
        out["region"] = str(raw.get("region") or "us-east-1")
    if raw.get("warehouse"):
        out["warehouse"] = str(raw["warehouse"])[:300]
    props = raw.get("properties") or {}
    if not isinstance(props, dict) or any(re.search(r"(secret|password|token|credential|key)", str(k), re.I) for k in props):
        raise BadRequest("Catalog properties must not hold secrets; use the catalog token or credential fields.")
    out["properties"] = {str(k)[:100]: str(v)[:500] for k, v in props.items()}
    return out


def check_config(role: str, kind: str, raw: dict) -> dict:
    if role not in ROLES or kind not in TYPES[role]:
        raise BadRequest(f"A {role} connection type must be one of {', '.join(TYPES.get(role, ()))}.")
    raw = dict(raw or {})
    internal = bool(raw.get("internal"))
    if kind == "local":
        return {"catalog": _catalog(raw.get("catalog"), internal)} if role == "lakehouse" else {}
    if kind == "s3":
        preset_name = raw.get("preset") or "aws-s3"
        if preset_name not in s3.PRESETS:
            raise BadRequest(f"The preset must be one of {', '.join(s3.PRESETS)}.")
        preset = s3.PRESETS[preset_name]
        out = {
            "preset": preset_name, "internal": internal,
            "bucket": str(raw.get("bucket") or "").strip(), "prefix": str(raw.get("prefix") or "").strip().strip("/"),
            "region": str(raw.get("region") or preset["region"]).strip(),
            "addressing_style": raw.get("addressing_style") or preset["addressing_style"],
            "signature_version": raw.get("signature_version") or preset["signature_version"],
            "checksum": raw.get("checksum") or preset["checksum"],
            "sse": raw.get("sse") or preset["sse"], "kms_key_id": str(raw.get("kms_key_id") or "").strip(),
            "verify_tls": _bool(raw.get("verify_tls"), True), "ca_bundle": str(raw.get("ca_bundle") or "").strip(),
            "credential_source": raw.get("credential_source") or "static",
            "multipart_threshold_mb": _int(raw.get("multipart_threshold_mb"), 64, 5, 5120, "The multipart threshold"),
            "multipart_chunk_mb": _int(raw.get("multipart_chunk_mb"), 16, 5, 512, "The multipart part size"),
        }
        if not _BUCKET.match(out["bucket"]):
            raise BadRequest("Enter the bucket name.")
        if not _PREFIX.match(out["prefix"]) or ".." in out["prefix"].split("/"):
            raise BadRequest("The prefix may only hold letters, digits and . _ / = -")
        for field, allowed in (("addressing_style", s3.ADDRESSING), ("signature_version", s3.SIGNATURES), ("checksum", s3.CHECKSUMS),
                               ("sse", s3.SSE), ("credential_source", ("static", "default"))):
            if out[field] not in allowed:
                raise BadRequest(f"{field} must be one of {', '.join(allowed)}.")
        if out["sse"] == "aws:kms" and not out["kms_key_id"] and preset_name != "aws-s3":
            raise BadRequest("SSE-KMS on an S3-compatible store needs the KMS key id.")
        if not out["verify_tls"] and not internal:
            raise BadRequest("Only internal connections may switch off TLS certificate checks.")
        if out["ca_bundle"]:
            from pathlib import Path

            if not Path(out["ca_bundle"]).is_file():
                raise BadRequest("The CA bundle must be the path of a PEM file readable by the app.")
        endpoint = str(raw.get("endpoint_url") or "").strip()
        if endpoint:
            out["endpoint_url"] = netguard.check_url(endpoint, internal)
        elif preset["endpoint_required"]:
            raise BadRequest(f"{preset['label']} needs an endpoint URL, such as https://objects.example.com:{preset['default_port']}.")
        out["catalog"] = _catalog(raw.get("catalog"), internal)
        return out
    if kind == "adls":
        out = {"account_name": str(raw.get("account_name") or ""), "container": str(raw.get("container") or ""),
               "prefix": str(raw.get("prefix") or "").strip("/"), "internal": internal, "catalog": _catalog(raw.get("catalog"), internal)}
        if not re.fullmatch(r"[a-z0-9]{3,24}", out["account_name"]) or not out["container"]:
            raise BadRequest("Enter the storage account name (3-24 lower-case letters and digits) and the container.")
        return out
    if kind == "gcs":
        out = {"bucket": str(raw.get("bucket") or ""), "prefix": str(raw.get("prefix") or "").strip("/"), "internal": internal,
               "catalog": _catalog(raw.get("catalog"), internal)}
        if not _BUCKET.match(out["bucket"]):
            raise BadRequest("Enter the bucket name.")
        return out
    # impala or hive
    if str(raw.get("host") or "").lower().startswith("jdbc:"):
        raw = {**raw, **cdw.parse_jdbc(raw["host"])}
    out = {
        "type": kind, "host": str(raw.get("host") or "").strip(), "port": _int(raw.get("port"), 443, 1, 65535, "The port"),
        "http_path": str(raw.get("http_path") or "cliservice").strip("/"), "use_ssl": _bool(raw.get("use_ssl"), True),
        "verify_ssl": _bool(raw.get("verify_ssl"), True), "auth": raw.get("auth") or "ldap", "username": str(raw.get("username") or "").strip(),
        "database": str(raw.get("database") or "default").strip(), "internal": internal,
        "publish_mode": raw.get("publish_mode") or "ctas_from_parquet",
    }
    if out["auth"] not in ("ldap", "jwt", "none"):
        raise BadRequest("Warehouse sign-in must be ldap, jwt or none.")
    if out["publish_mode"] not in cdw.PUBLISH_MODES:
        raise BadRequest(f"publish_mode must be one of {', '.join(cdw.PUBLISH_MODES)}.")
    if not re.fullmatch(r"[A-Za-z0-9_./-]{1,100}", out["http_path"]):
        raise BadRequest("The HTTP path may only hold letters, digits and _ . / -")
    if not internal and (not out["use_ssl"] or not out["verify_ssl"]):
        raise BadRequest("Only internal connections may switch off TLS or certificate checks.")
    netguard.check_host(out["host"], out["port"], internal)
    return out


def _check_secrets(kind: str, values: dict) -> dict:
    allowed = SECRETS.get(kind, ())
    out = {}
    for name, value in (values or {}).items():
        if name not in allowed:
            raise BadRequest(f"{name} is not a secret of a {kind} connection. Secrets are: {', '.join(allowed) or 'none'}.")
        text = str(value or "").strip()
        if text:
            out[name] = text[:20000]
    return out


# --- create, change, test, remove -----------------------------------------------------------

def create(payload: dict) -> dict:
    ensure_builtins()
    role, kind = str(payload.get("role") or ""), str(payload.get("type") or "")
    name = str(payload.get("name") or "").strip()
    if not _NAME.match(name):
        raise BadRequest("Names are 1 to 64 letters, digits, spaces, dots, dashes or underscores.")
    if kind == "local" and role == "warehouse":
        raise BadRequest("There is one local warehouse, and it is built in.")
    config = check_config(role, kind, payload.get("config") or {})
    secrets = _check_secrets(kind, payload.get("secrets") or {})
    storage = _storage(role, str(payload.get("storage_id") or ""))
    cid = db.new_id("c")
    sealed = {key: secret_store.seal(value, _context(cid, key)) for key, value in secrets.items()}
    with db.connect() as conn:
        if conn.execute("SELECT 1 FROM connections WHERE name = ?", (name,)).fetchone():
            raise BadRequest(f"There is already a connection called {name}.")
        conn.execute(
            "INSERT INTO connections (id, name, role, type, config, secrets, storage_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (cid, name, role, kind, db.dumps(config), db.dumps(sealed), storage, db.now(), db.now()),
        )
    if payload.get("is_default"):
        set_default(cid)
    audit.record("connection.create", connection=cid, name=name, role=role, type=kind, secrets=sorted(secrets))
    return get(cid)


def _storage(role: str, storage_id: str) -> str:
    if role != "warehouse":
        return ""
    found = usable(storage_id or default_id("lakehouse"), "lakehouse")
    return found["id"]


def update(cid: str, payload: dict) -> dict:
    current = record(cid)
    builtin = current["id"] in (LOCAL_LAKEHOUSE, LOCAL_WAREHOUSE)
    fields: dict = {}
    if "name" in payload and not builtin:
        name = str(payload["name"]).strip()
        if not _NAME.match(name):
            raise BadRequest("Names are 1 to 64 letters, digits, spaces, dots, dashes or underscores.")
        fields["name"] = name
    if "config" in payload:
        merged = {**db.loads(current["config"], {}), **(payload.get("config") or {})}
        fields["config"] = db.dumps(check_config(current["role"], current["type"], merged))
    rotated = []
    if "secrets" in payload or "clear_secrets" in payload:
        sealed = db.loads(current["secrets"], {})
        for key, value in _check_secrets(current["type"], payload.get("secrets") or {}).items():
            sealed[key] = secret_store.seal(value, _context(current["id"], key))
            rotated.append(key)
        for key in payload.get("clear_secrets") or []:
            sealed.pop(str(key), None)
            rotated.append(str(key))
        fields["secrets"] = db.dumps(sealed)
    if "storage_id" in payload and current["role"] == "warehouse" and not builtin:
        fields["storage_id"] = _storage("warehouse", str(payload["storage_id"]))
    if "disabled" in payload:
        if builtin and payload["disabled"]:
            raise BadRequest("The built-in local connections cannot be disabled.")
        fields["disabled"] = 1 if payload["disabled"] else 0
    if fields:
        fields["updated_at"] = db.now()
        with db.connect() as conn:
            conn.execute(f"UPDATE connections SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", (*fields.values(), current["id"]))
        iceberg.forget(current["id"])
    if payload.get("is_default"):
        set_default(current["id"])
    audit.record("connection.update", connection=current["id"], changed=sorted(k for k in fields if k != "updated_at"), rotated=sorted(rotated))
    return get(current["id"])


def set_default(cid: str) -> None:
    found = record(cid)
    if found["disabled"]:
        raise BadRequest("A disabled connection cannot be the default.")
    with db.connect() as conn:
        conn.execute("UPDATE connections SET is_default = 0 WHERE role = ?", (found["role"],))
        conn.execute("UPDATE connections SET is_default = 1 WHERE id = ?", (found["id"],))


def delete(cid: str) -> None:
    current = record(cid)
    if current["id"] in (LOCAL_LAKEHOUSE, LOCAL_WAREHOUSE):
        raise BadRequest("The built-in local connections cannot be removed.")
    with db.connect() as conn:
        used = conn.execute("SELECT COUNT(*) FROM datasets WHERE lakehouse_id = ? OR warehouse_id = ?", (current["id"], current["id"])).fetchone()[0]
        storage_of = conn.execute("SELECT COUNT(*) FROM connections WHERE storage_id = ?", (current["id"],)).fetchone()[0]
        if used or storage_of:
            raise BadRequest(f"{current['name']} still holds {used} datasets and is the storage of {storage_of} warehouses. Disable it instead, or move them first.")
        conn.execute("DELETE FROM connections WHERE id = ?", (current["id"],))
    iceberg.forget(current["id"])
    audit.record("connection.delete", connection=current["id"], name=current["name"])


# --- using connections ----------------------------------------------------------------------

def store_for(lakehouse: dict):
    config = db.loads(lakehouse["config"], {})
    if lakehouse["type"] == "local":
        return LocalStore(sub_dir("lakehouse") / lakehouse["id"])
    if lakehouse["type"] == "s3":
        if config.get("endpoint_url"):
            netguard.check_url(config["endpoint_url"], bool(config.get("internal")))
        return s3.S3Store(config, secrets_of(lakehouse))
    return StubStore(lakehouse["type"], STUBS.get(lakehouse["type"], ""))


def catalog_for(lakehouse: dict):
    config = db.loads(lakehouse["config"], {})
    return iceberg.catalog(lakehouse["id"], config.get("catalog") or {}, secrets_of(lakehouse), store_for(lakehouse))


def namespace_for(lakehouse: dict) -> str:
    return iceberg.namespace(db.loads(lakehouse["config"], {}).get("catalog") or {})


def warehouse_for(record_: dict) -> cdw.Warehouse:
    config = db.loads(record_["config"], {})
    netguard.check_host(config["host"], config["port"], bool(config.get("internal")))
    return cdw.Warehouse(config, secrets_of(record_))


def test(cid: str, write: bool = True) -> dict:
    current = record(cid)
    steps, ok, error = [], True, ""
    try:
        if current["role"] == "lakehouse":
            store = store_for(current)
            steps += store.check(write=write)
            cat = catalog_for(current)
            cat.list_namespaces()
            steps.append(f"Iceberg catalog ({(db.loads(current['config'], {}).get('catalog') or {}).get('type', 'sql')}) answered.")
        elif current["type"] == "local":
            steps.append("The local warehouse reads Iceberg tables with DuckDB; nothing to connect to.")
        else:
            steps += warehouse_for(current).check()
            storage = record(current["storage_id"])
            steps.append(f"Publishes through the lakehouse connection {storage['name']}.")
    except BadRequest as exc:
        ok, error = False, str(exc)
    result = {"ok": ok, "steps": steps, "error": error, "at": db.now()}
    with db.connect() as conn:
        conn.execute("UPDATE connections SET last_test = ? WHERE id = ?", (db.dumps(result), current["id"]))
    audit.record("connection.test", connection=current["id"], ok=ok)
    return result


def presets() -> dict:
    return {"s3": s3.PRESETS, "catalog_types": list(iceberg.CATALOG_TYPES), "types": TYPES, "secrets": SECRETS,
            "publish_modes": list(cdw.PUBLISH_MODES), "stubs": STUBS}
