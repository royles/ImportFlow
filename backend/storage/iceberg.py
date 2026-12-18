"""Iceberg tables for structured data, written with pyiceberg.

Each lakehouse connection has an Iceberg catalog. By default it is a SQL catalog in a
SQLite file under the data directory, with table files in the connection's object store;
a REST, Hive Metastore or AWS Glue catalog can be configured instead. Tables live in one
namespace per connection (`importflow` unless configured).
"""

import hashlib
import json
import threading

import pyarrow as pa

from backend.errors import BadRequest
from backend.settings import sub_dir

_lock = threading.Lock()
_catalogs: dict[str, tuple[str, object]] = {}
CATALOG_TYPES = ("sql", "rest", "hive", "glue")


def _fingerprint(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def catalog(connection_id: str, settings: dict, secrets: dict, store):
    """The pyiceberg catalog for a lakehouse connection, built once per configuration."""
    warehouse, io_props = store.iceberg()
    kind = settings.get("type") or "sql"
    if kind not in CATALOG_TYPES:
        raise BadRequest(f"The Iceberg catalog type must be one of {', '.join(CATALOG_TYPES)}.")
    key = _fingerprint(connection_id, settings, sorted(secrets), warehouse, sorted(io_props))
    with _lock:
        cached = _catalogs.get(connection_id)
        if cached and cached[0] == key:
            return cached[1]
    extra = {str(k): str(v) for k, v in (settings.get("properties") or {}).items()}
    name = f"importflow_{connection_id}".replace("-", "_")
    try:
        if kind == "sql":
            from pyiceberg.catalog.sql import SqlCatalog

            uri = settings.get("uri") or f"sqlite:///{sub_dir('iceberg') / (connection_id + '.db')}"
            built = SqlCatalog(name, uri=uri, warehouse=settings.get("warehouse") or warehouse, **io_props, **extra)
        else:
            from pyiceberg.catalog import load_catalog

            props = {"type": kind, "warehouse": settings.get("warehouse") or warehouse, **io_props, **extra}
            if settings.get("uri"):
                props["uri"] = settings["uri"]
            if kind == "rest":
                if secrets.get("catalog_token"):
                    props["token"] = secrets["catalog_token"]
                if secrets.get("catalog_credential"):
                    props["credential"] = secrets["catalog_credential"]
            if kind == "glue" and settings.get("region"):
                props["glue.region"] = settings["region"]
            built = load_catalog(name, **props)
    except ImportError as exc:
        raise BadRequest(f"The {kind} Iceberg catalog needs an optional package: {exc.name}. Install it into the runtime.") from exc
    except Exception as exc:
        raise BadRequest(f"The Iceberg catalog could not be opened: {str(exc).splitlines()[0][:300]}") from exc
    with _lock:
        _catalogs[connection_id] = (key, built)
    return built


def forget(connection_id: str) -> None:
    with _lock:
        _catalogs.pop(connection_id, None)


def namespace(settings: dict) -> str:
    return (settings or {}).get("namespace") or "importflow"


def _icebergable(table: pa.Table) -> pa.Table:
    """Arrow types pyiceberg cannot store are widened: null-only columns to text, unsigned to signed, large to normal text."""
    fields = []
    for field in table.schema:
        kind = field.type
        if pa.types.is_null(kind) or pa.types.is_large_string(kind) or pa.types.is_dictionary(kind):
            kind = pa.string()
        elif pa.types.is_unsigned_integer(kind):
            kind = pa.int64()
        elif pa.types.is_timestamp(kind) and kind.unit == "ns":
            kind = pa.timestamp("us", tz=kind.tz)
        elif pa.types.is_integer(kind) and kind.bit_width < 32:
            kind = pa.int32()
        fields.append(pa.field(field.name, kind))
    return table.cast(pa.schema(fields))


def write(cat, ns: str, name: str, data: pa.Table, mode: str, properties: dict | None = None) -> dict:
    """Write `data` as table `ns.name`: create (new), replace (overwrite) or append. Returns where it went."""
    from pyiceberg.exceptions import NoSuchTableError

    data = _icebergable(data)
    identifier = (ns, name)
    try:
        cat.create_namespace_if_not_exists(ns)
        try:
            table = cat.load_table(identifier)
        except NoSuchTableError:
            table = cat.create_table(identifier, schema=data.schema)
            mode = "create"
        if mode in ("replace", "create"):
            try:
                with table.update_schema() as update:
                    update.union_by_name(data.schema)
                table = cat.load_table(identifier)
                table.overwrite(_align(data, table))
            except (ValueError, TypeError) as exc:
                if mode == "create":
                    raise
                # Types changed incompatibly: start the table again rather than fail the replace.
                cat.drop_table(identifier)
                table = cat.create_table(identifier, schema=data.schema)
                table.append(data)
                _ = exc
        else:
            try:
                with table.update_schema() as update:
                    update.union_by_name(data.schema)
            except (ValueError, TypeError) as exc:
                raise BadRequest(f"The new rows do not fit the existing table: {str(exc).splitlines()[0][:200]}") from exc
            table = cat.load_table(identifier)
            table.append(_align(data, table))
        if properties:
            with table.transaction() as tx:
                tx.set_properties(properties)
        table = cat.load_table(identifier)
    except BadRequest:
        raise
    except Exception as exc:
        raise BadRequest(f"Writing the Iceberg table {ns}.{name} failed: {str(exc).splitlines()[0][:300]}") from exc
    snapshot = table.current_snapshot()
    return {
        "identifier": f"{ns}.{name}", "location": table.location(), "metadata_location": table.metadata_location,
        "snapshot_id": snapshot.snapshot_id if snapshot else None, "rows": data.num_rows,
    }


def _align(data: pa.Table, table) -> pa.Table:
    """`data` with the table's columns in order, adding nulls for columns it lacks and casting to the table's types."""
    schema = table.schema().as_arrow()
    columns = []
    for field in schema:
        if field.name in data.column_names:
            column = data.column(field.name)
            columns.append(column if column.type == field.type else column.cast(field.type))
        else:
            columns.append(pa.nulls(data.num_rows, type=field.type))
    return pa.Table.from_arrays(columns, schema=schema)


def load(cat, identifier: str):
    from pyiceberg.exceptions import NoSuchTableError

    try:
        return cat.load_table(tuple(identifier.split(".", 1)))
    except NoSuchTableError as exc:
        raise BadRequest(f"The Iceberg table {identifier} no longer exists.") from exc


def read(cat, identifier: str, limit: int | None = None, snapshot_id: int | None = None) -> pa.Table:
    table = load(cat, identifier)
    scan = table.scan(limit=limit, snapshot_id=snapshot_id) if snapshot_id else table.scan(limit=limit)
    return scan.to_arrow()


def data_files(cat, identifier: str) -> list[str]:
    return [task.file.file_path for task in load(cat, identifier).scan().plan_files()]


def restore(cat, identifier: str, snapshot_id: int | None) -> dict:
    """Put the table back to an earlier snapshot by writing that snapshot's rows as the current data (or empty it)."""
    table = load(cat, identifier)
    if snapshot_id:
        data = table.scan(snapshot_id=snapshot_id).to_arrow()
    else:
        data = table.schema().as_arrow().empty_table()
    table.overwrite(_align(data, table))
    table = load(cat, identifier)
    return {"snapshot_id": table.current_snapshot().snapshot_id if table.current_snapshot() else None, "rows": data.num_rows}


def drop(cat, identifier: str) -> None:
    try:
        cat.drop_table(tuple(identifier.split(".", 1)))
    except Exception:
        pass


def list_tables(cat, ns: str) -> list[str]:
    try:
        return [".".join(item) for item in cat.list_tables(ns)]
    except Exception as exc:
        raise BadRequest(f"Could not list Iceberg tables in {ns}: {str(exc).splitlines()[0][:200]}") from exc
