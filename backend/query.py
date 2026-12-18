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

from backend import catalog, connections, engine, sql_guard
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
    return {
        "sql": checked.sql, "columns": [{"name": f.name, "type": str(f.type)} for f in result.schema], "rows": engine.rows_of(result, limit),
        "row_count": min(result.num_rows, limit), "limited": checked.limited and result.num_rows >= limit,
        "tables": [name for _, name in checked.tables], "elapsed_ms": int((time.time() - started) * 1000),
    }


def tables_for_caller() -> list[dict]:
    """What a person or agent may query: table, dataset and columns."""
    return [{"table": t["name"], "dataset_id": t["dataset"]["id"], "dataset": t["dataset"]["name"], "kind": t["dataset"]["kind"],
             "view": bool(t["entry"].get("view")), "columns": t["columns"]} for t in catalog.readable_tables()]
