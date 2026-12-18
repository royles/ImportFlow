"""DuckDB, used in memory for typing, profiling, validation and read-only queries.

Every connection is locked: no extensions, no network, and file access only to the
folders it is given before the lock (`allowed`), so neither a query nor a crafted file
can make DuckDB read anything else.
"""

import datetime as dt
import decimal
import math

import duckdb
import pyarrow as pa

from backend import dialects, infer


def connect(allowed: list[str] | None = None) -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:", config={"autoinstall_known_extensions": False, "autoload_known_extensions": False})
    conn.execute("SET threads = 4")
    if allowed:
        folders = ", ".join("'" + folder.rstrip("/").replace("'", "''") + "/'" for folder in allowed)
        conn.execute(f"SET allowed_directories = [{folders}]")
    conn.execute("SET enable_external_access = false")
    conn.execute("SET lock_configuration = true")
    return conn


def jsonable(value):
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (dt.date, dt.datetime, dt.time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    return str(value)


def rows_of(table: pa.Table, limit: int = 50) -> list[list]:
    return [[jsonable(value) for value in row.values()] for row in table.slice(0, limit).to_pylist()]


def apply_types(source: pa.Table, columns: list[dict]) -> tuple[pa.Table, dict]:
    """The table with each kept column renamed and cast. `columns`: [{source, name, type, format, include}].

    Returns (typed table, {column name: values that could not be converted})."""
    kept = [c for c in columns if c.get("include", True)]
    if not kept:
        from backend.errors import BadRequest

        raise BadRequest("Keep at least one column.")
    conn = connect()
    try:
        conn.register("src", source)
        typed = source.schema
        parts, checks = [], []
        for column in kept:
            src = column["source"]
            is_text = pa.types.is_string(typed.field(src).type) or pa.types.is_large_string(typed.field(src).type)
            if is_text:
                expr = infer.cast_sql(src, column["type"], column.get("format", ""))
            else:
                expr = f"TRY_CAST({dialects.quote(src)} AS {column['type']})" if column.get("type") else dialects.quote(src)
            parts.append(f"{expr} AS {dialects.quote(column['name'])}")
            nonnull = (f"NOT (lower(trim({dialects.quote(src)})) IN ({', '.join(repr(n) for n in sorted(infer._NULLS))}) OR {dialects.quote(src)} IS NULL)"
                       if is_text else f"{dialects.quote(src)} IS NOT NULL")
            checks.append(f"COUNT(*) FILTER (WHERE {nonnull} AND ({expr}) IS NULL)")
        result = conn.sql(f"SELECT {', '.join(parts)} FROM src").to_arrow_table()
        failed = conn.execute(f"SELECT {', '.join(checks)} FROM src").fetchone()
        return result, {c["name"]: int(n) for c, n in zip(kept, failed) if n}
    finally:
        conn.close()


def profile(table: pa.Table, top: int = 5) -> dict:
    """Rows, and per column: type, nulls, distinct (approximate), min, max, mean and the most common values."""
    conn = connect()
    try:
        conn.register("t", table)
        out = {"rows": table.num_rows, "columns": []}
        for field in table.schema:
            q = dialects.quote(field.name)
            numeric = pa.types.is_integer(field.type) or pa.types.is_floating(field.type) or pa.types.is_decimal(field.type)
            orderable = numeric or pa.types.is_temporal(field.type) or pa.types.is_string(field.type)
            stats = conn.execute(
                f"SELECT COUNT(*) FILTER (WHERE {q} IS NULL), approx_count_distinct({q})"
                + (f", MIN({q}), MAX({q})" if orderable else ", NULL, NULL")
                + (f", AVG({q}::DOUBLE), STDDEV_SAMP({q}::DOUBLE)" if numeric else ", NULL, NULL")
                + " FROM t"
            ).fetchone()
            common = conn.execute(f"SELECT {q}, COUNT(*) AS n FROM t WHERE {q} IS NOT NULL GROUP BY 1 ORDER BY n DESC, 1 LIMIT {top}").fetchall()
            out["columns"].append({
                "name": field.name, "type": str(field.type), "nulls": stats[0], "distinct": stats[1],
                "min": jsonable(stats[2]), "max": jsonable(stats[3]), "mean": jsonable(stats[4]), "stddev": jsonable(stats[5]),
                "top": [{"value": jsonable(v), "count": n} for v, n in common],
                "null_ratio": round(stats[0] / table.num_rows, 4) if table.num_rows else 0,
            })
        return out
    finally:
        conn.close()


RULES = ("required", "unique", "min", "max", "allowed", "pattern")


def validate(table: pa.Table, rules: list[dict]) -> dict:
    """Check rules against the whole table. Each rule: {column, rule, value}. Returns {passed, results}."""
    from backend.errors import BadRequest

    conn = connect()
    results = []
    try:
        conn.register("t", table)
        for rule in rules or []:
            column, kind, value = str(rule.get("column") or ""), str(rule.get("rule") or ""), rule.get("value")
            if column not in table.column_names:
                raise BadRequest(f"The rule names a column that is not kept: {column!r}.")
            if kind not in RULES:
                raise BadRequest(f"Rules are: {', '.join(RULES)}.")
            q = dialects.quote(column)
            if kind == "required":
                sql, params = f"SELECT COUNT(*) FROM t WHERE {q} IS NULL", []
            elif kind == "unique":
                sql, params = f"SELECT COALESCE(SUM(n - 1), 0) FROM (SELECT COUNT(*) n FROM t WHERE {q} IS NOT NULL GROUP BY {q})", []
            elif kind in ("min", "max"):
                field_type = table.schema.field(column).type
                operator = "<" if kind == "min" else ">"
                if pa.types.is_temporal(field_type):
                    target = "DATE" if pa.types.is_date(field_type) else "TIMESTAMP"
                    sql, params = f"SELECT COUNT(*) FROM t WHERE {q} {operator} TRY_CAST(? AS {target})", [str(value)]
                else:
                    try:
                        number = float(value)
                    except (TypeError, ValueError):
                        raise BadRequest(f"The {kind} rule on {column} needs a number.") from None
                    sql, params = f"SELECT COUNT(*) FROM t WHERE TRY_CAST({q} AS DOUBLE) {operator} ?", [number]
            elif kind == "allowed":
                options = [str(v).strip() for v in (value if isinstance(value, list) else str(value or "").split(",")) if str(v).strip()]
                sql, params = f"SELECT COUNT(*) FROM t WHERE {q} IS NOT NULL AND NOT list_contains(?, CAST({q} AS VARCHAR))", [options]
            else:
                if len(str(value or "")) > 500:
                    raise BadRequest("Patterns must be 500 characters or fewer.")
                sql, params = f"SELECT COUNT(*) FROM t WHERE {q} IS NOT NULL AND NOT regexp_full_match(CAST({q} AS VARCHAR), ?)", [str(value or "")]
            try:
                failures = conn.execute(sql, params).fetchone()[0]
            except duckdb.Error as exc:
                raise BadRequest(f"The {kind} rule on {column} could not be checked: {str(exc).splitlines()[0][:200]}") from exc
            results.append({"column": column, "rule": kind, "value": value, "failures": int(failures), "passed": not failures})
    finally:
        conn.close()
    return {"passed": all(item["passed"] for item in results), "results": results}
