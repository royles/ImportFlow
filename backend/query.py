"""Read-only SQL over the datasets a caller may see.

Every query passes the SQL guard (one SELECT, allowlisted functions, only the caller's
tables) and then runs in a locked in-memory DuckDB. Tables in the local lakehouse are read
straight from their Iceberg data files (the only folder DuckDB may open); tables in a remote
lakehouse or a registered CDW table are read through pyiceberg or the warehouse, up to
IMPORTFLOW_QUERY_SCAN_ROWS rows, and handed to DuckDB in memory. Views (unified views made
by merge actions) are expanded from their source tables, which the caller must also see.
"""

import threading
import time

import pyarrow as pa
import sqlglot
from sqlglot import exp

from backend import catalog, connections, engine, readcache, sql_guard
from backend.errors import BadRequest
from backend.settings import env_int, query_max_rows, query_timeout, sub_dir
from backend.storage import iceberg


def scan_rows() -> int:
    return env_int("QUERY_SCAN_ROWS", 2_000_000, 1000, 100_000_000)


def _allowed(tables: list[dict]) -> list[dict]:
    return [{"schema_name": "main", "table_name": t["name"]} for t in tables]


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _register(duck, item: dict) -> None:
    entry = item["entry"]
    name = item["name"]
    if entry.get("registered"):
        duck.register(name, catalog.read_table(entry, limit=scan_rows()))
        return
    lakehouse = connections.record(entry["lakehouse_id"])
    if lakehouse["type"] == "local":
        cat = connections.catalog_for(lakehouse)
        files = [f.removeprefix("file://") for f in iceberg.data_files(cat, entry["identifier"])]
        if files:
            listing = ", ".join("'" + f.replace("'", "''") + "'" for f in files)
            duck.execute(f"CREATE VIEW {_quote(name)} AS SELECT * FROM read_parquet([{listing}], union_by_name = true)")
            return
        duck.register(name, iceberg.load(cat, entry["identifier"]).schema().as_arrow().empty_table())
        return
    duck.register(name, catalog.read_table(entry, limit=scan_rows()))


def _view_sources(sql: str) -> set[str]:
    return {t.name.lower() for t in sqlglot.parse_one(sql, read="duckdb").find_all(exp.Table)}


def check_view(sql: str) -> None:
    """Views are written by ImportFlow, not typed in, so only the shape and the tables are checked here."""
    tree = sqlglot.parse_one(sql, read="duckdb")
    if not isinstance(tree, (exp.Select, exp.Union)):
        raise BadRequest("A view must be a SELECT.")
    readable = {t["name"].lower() for t in catalog.readable_tables()}
    missing = _view_sources(sql) - readable
    if missing:
        raise BadRequest(f"The view would read tables that are not available: {', '.join(sorted(missing))}.")


def run(sql: str, max_rows: int | None = None) -> dict:
    limit = max(1, min(int(max_rows or query_max_rows()), query_max_rows()))
    tables = catalog.readable_tables()
    by_name = {t["name"].lower(): t for t in tables}
    checked = sql_guard.check(sql, "duckdb", _allowed(tables), "main", "", limit)
    needed: list[dict] = []
    views: list[dict] = []
    for _, name in checked.tables:
        item = by_name[name]
        if item["entry"].get("view"):
            views.append(item)
            for source in _view_sources(item["dataset"]["view_sql"]):
                if source not in by_name:
                    raise BadRequest(f"The view {item['name']} reads a table you cannot see.")
                needed.append(by_name[source])
        else:
            needed.append(item)
    cache_key, ttl = _result_key(checked.sql, limit, needed, views)
    if cache_key:
        hit = readcache.get_result(cache_key)
        if hit is not None:
            return {**hit, "elapsed_ms": 0, "cached": True}
    folders = sorted({str(sub_dir("lakehouse"))})
    duck = engine.connect(folders)
    timer = threading.Timer(query_timeout(), duck.interrupt)
    started = time.time()
    try:
        seen = set()
        for item in needed:
            if item["name"] not in seen:
                _register(duck, item)
                seen.add(item["name"])
        for item in views:
            duck.execute(f"CREATE VIEW {_quote(item['name'])} AS {item['dataset']['view_sql']}")
        timer.start()
        result = duck.sql(checked.sql).to_arrow_table()
    except BadRequest:
        raise
    except Exception as exc:
        message = str(exc).splitlines()[0][:300]
        if "INTERRUPT" in message.upper():
            raise BadRequest(f"The query took longer than {query_timeout()} seconds and was stopped.") from exc
        raise BadRequest(f"The query failed: {message}") from exc
    finally:
        timer.cancel()
        duck.close()
    if isinstance(result, pa.RecordBatchReader):
        result = result.read_all()
    answer = {
        "sql": checked.sql, "columns": [{"name": f.name, "type": str(f.type)} for f in result.schema], "rows": engine.rows_of(result, limit),
        "row_count": min(result.num_rows, limit), "limited": checked.limited and result.num_rows >= limit,
        "tables": [name for _, name in checked.tables], "elapsed_ms": int((time.time() - started) * 1000),
    }
    if cache_key:
        readcache.put_result(cache_key, answer, ttl=ttl)
    return answer


def _result_key(sql: str, limit: int, needed: list[dict], views: list[dict]) -> tuple[tuple | None, float | None]:
    """A cache key for a query result, or none when any table it reads cannot be pinned to a snapshot."""
    parts, ttl = [], None
    for item in needed:
        found = catalog.cache_key(item["entry"])
        if found is None:
            return None, None
        parts.append((item["name"], found[0]))
        ttl = found[1] if ttl is None else min(ttl, found[1])
    return (sql, limit, scan_rows(), tuple(sorted(set(parts))), tuple(sorted(v["dataset"]["view_sql"] for v in views))), ttl


def kind_of_type(arrow_type: str) -> str:
    """numeric, temporal, boolean or text, from an Arrow type name."""
    name = (arrow_type or "").lower()
    if name.startswith(("int", "uint", "float", "double", "decimal", "halffloat")):
        return "numeric"
    if name.startswith(("date", "timestamp", "time")):
        return "temporal"
    if name.startswith("bool"):
        return "boolean"
    return "text"


def tables_for_caller() -> list[dict]:
    """What a person or agent may query: table, dataset and columns."""
    return [{"table": t["name"], "dataset_id": t["dataset"]["id"], "dataset": t["dataset"]["name"], "kind": t["dataset"]["kind"],
             "view": bool(t["entry"].get("view")), "rows": t["entry"].get("rows"),
             "columns": [{**c, "kind": kind_of_type(c.get("type", ""))} for c in t["columns"]]} for t in catalog.readable_tables()]


def _table_columns(table: str) -> dict:
    found = next((t for t in tables_for_caller() if t["table"].lower() == str(table).lower()), None)
    if found is None:
        raise BadRequest(f"There is no table {table!r} that you can query.")
    return found


def column_values(table: str, column: str, limit: int = 20) -> dict:
    """The most common values of a column with their counts, and its range and how full it is."""
    found = _table_columns(table)
    names = {c["name"]: c for c in found["columns"]}
    if column not in names:
        raise BadRequest(f"{column!r} is not a column of {found['table']}.")
    ident, col = _quote(found["table"]), _quote(column)
    limit = max(1, min(int(limit or 20), 100))
    values = run(f"SELECT {col} AS value, COUNT(*) AS rows_count FROM {ident} GROUP BY {col} ORDER BY COUNT(*) DESC, 1 LIMIT {limit}", limit)
    stats = None
    try:
        out = run(f"SELECT MIN({col}) AS min_value, MAX({col}) AS max_value, COUNT({col}) AS non_null, COUNT(*) AS total FROM {ident}", 1)
        stats = dict(zip([c["name"] for c in out["columns"]], out["rows"][0])) if out["rows"] else None
    except BadRequest:
        pass
    return {"table": found["table"], "column": column, "type": names[column]["type"], "kind": names[column]["kind"], "values": values["rows"], "stats": stats}


_AGGREGATES = {"sum", "avg", "min", "max", "count", "count_distinct"}
_GRAINS = {"day", "week", "month", "quarter", "year"}
_MEASURE_KINDS = {"sum": ("numeric",), "avg": ("numeric",), "min": ("numeric", "temporal"), "max": ("numeric", "temporal")}


def build(payload: dict) -> dict:
    """Write the SQL for 'a measure by a dimension' on one table. The person can edit it before it runs."""
    found = _table_columns(payload.get("table"))
    kinds = {c["name"]: c["kind"] for c in found["columns"]}
    dimension = str(payload.get("dimension") or "").strip()
    measure = str(payload.get("measure") or "").strip()
    aggregate = str(payload.get("aggregate") or "sum").lower()
    grain = str(payload.get("grain") or "").lower()
    if aggregate not in _AGGREGATES:
        raise BadRequest(f"aggregate must be one of: {', '.join(sorted(_AGGREGATES))}.")
    for label, name in (("dimension", dimension), ("measure", measure)):
        if name and name not in kinds:
            raise BadRequest(f"The {label} {name!r} is not a column of {found['table']}.")
    allowed = _MEASURE_KINDS.get(aggregate)
    if measure and allowed and kinds[measure] not in allowed:
        raise BadRequest(f"{aggregate.upper()} needs a {' or '.join(allowed)} column, but {measure!r} is {kinds[measure]}. Pick another column, or count the rows instead.")
    if grain and dimension and kinds.get(dimension) != "temporal":
        raise BadRequest(f"A date grain needs a date or time column, but {dimension!r} is {kinds.get(dimension)}.")
    if grain and grain not in _GRAINS:
        raise BadRequest(f"grain must be one of: {', '.join(sorted(_GRAINS))}.")
    limit = max(1, min(int(payload.get("limit") or 200), query_max_rows()))
    table = _quote(found["table"])
    if not dimension and not measure:
        return {"sql": f"SELECT *\nFROM {table}\nLIMIT {limit}"}
    if aggregate != "count" and not measure:
        aggregate = "count"
    parts = []
    if dimension:
        col = _quote(dimension)
        expr, alias = (f"date_trunc('{grain}', {col})", f"{dimension}_{grain}") if grain else (col, dimension)
        parts.append(f"{expr} AS {_quote(alias)}")
    if aggregate == "count" and not measure:
        agg, alias = "COUNT(*)", "row_count"
    elif aggregate == "count_distinct":
        agg, alias = f"COUNT(DISTINCT {_quote(measure)})", f"distinct_{measure}"
    elif aggregate == "count":
        agg, alias = f"COUNT({_quote(measure)})", f"count_{measure}"
    else:
        agg, alias = f"{aggregate.upper()}({_quote(measure)})", f"{aggregate}_{measure}"
    parts.append(f"{agg} AS {_quote(alias)}")
    sql = f"SELECT {', '.join(parts)}\nFROM {table}"
    if dimension:
        sql += f"\nGROUP BY 1\nORDER BY {'1' if grain else '2 DESC'}"
    return {"sql": sql + f"\nLIMIT {limit}"}
