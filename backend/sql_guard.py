"""Only let read-only SQL over the datasets the caller may see reach DuckDB.

The SQL is parsed as DuckDB. It must be exactly one SELECT (or WITH ... SELECT,
or a UNION of them), may only read dataset tables the caller can see, and may
only call functions on the allowlist in
`sql_functions`. Rows may only come from catalog tables, CTEs and subqueries:
LATERAL, table functions and UNNEST of anything but a column are refused, since
DuckDB and Trino use them to read files, URLs and other systems. A row limit is
added when there is none.

This is a second line of defence: the DuckDB connection itself has external
access switched off and may only read the dataset files the query needs.
"""

from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, SqlglotError

from backend import coltypes, dialects, sql_functions
from backend.errors import BadRequest

_FORBIDDEN = tuple(
    getattr(exp, name)
    for name in (
        "Insert", "Update", "Delete", "Drop", "Create", "Alter", "Merge", "Command", "Use", "TruncateTable",
        "Copy", "Grant", "Revoke", "Set", "Commit", "Rollback", "Transaction", "Attach", "Detach", "LoadData",
        "Pragma", "AlterTable",
    )
    if hasattr(exp, name)
)


@dataclass
class Checked:
    sql: str
    tables: list[tuple[str, str]] = field(default_factory=list)
    limited: bool = False


def check(sql: str, dialect: str, allowed: list[dict], default_schema: str, catalog: str, max_rows: int) -> Checked:
    """Validate `sql` and return what to run.

    allowed: the tables the caller may read, each {"schema_name", "table_name"}.
    default_schema: the schema an unqualified table name belongs to.
    """
    text = str(sql or "").strip()
    if not text:
        raise BadRequest("Write a SQL query first.")
    read = dialects.get(dialect)["sqlglot"]
    try:
        statements = [item for item in sqlglot.parse(text, read=read) if item is not None]
    except (ParseError, SqlglotError) as exc:
        raise BadRequest(f"That SQL could not be parsed as {dialects.get(dialect)['label']}: {_short(exc)}") from exc
    if len(statements) != 1:
        raise BadRequest("Run one SELECT statement at a time.")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Subquery)):
        raise BadRequest("Only SELECT queries are allowed.")
    for node in tree.walk():
        if isinstance(node, _FORBIDDEN):
            raise BadRequest("Only read-only SELECT queries are allowed.")
        if isinstance(node, exp.Select) and node.args.get("into"):
            raise BadRequest("SELECT ... INTO is not allowed.")
        _check_node(node)

    by_name: dict[str, list[str]] = {}
    pairs = set()
    for item in allowed:
        schema, table = str(item["schema_name"]).lower(), str(item["table_name"]).lower()
        pairs.add((schema, table))
        by_name.setdefault(table, []).append(schema)

    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    used: list[tuple[str, str]] = []
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise BadRequest("Table functions are not allowed. Query tables from the catalog.")
        name = table.name.lower()
        schema = (table.args["db"].name if table.args.get("db") else "").lower()
        cat = (table.args["catalog"].name if table.args.get("catalog") else "").lower()
        if not schema and name in cte_names:
            continue
        if cat and catalog and cat != catalog.lower():
            raise BadRequest(f"The catalog {table.args['catalog'].name!r} is not available.")
        if not schema:
            candidates = by_name.get(name, [])
            if default_schema.lower() in candidates:
                schema = default_schema.lower()
            elif len(candidates) == 1:
                schema = candidates[0]
            elif len(candidates) > 1:
                raise BadRequest(f"The table {table.name!r} exists in several schemas. Qualify it as schema.{table.name}.")
        if (schema, name) not in pairs:
            where = f"{schema}.{name}" if schema else name
            raise BadRequest(
                f"The table {where!r} is not available. Use only the dataset tables listed for you."
            )
        used.append((schema, name))

    _check_real_data(tree, used, allowed)

    final = text.rstrip().rstrip(";").rstrip()
    limited = False
    limit = tree.args.get("limit")
    if limit is None:
        limited = True
        if "--" in final or "/*" in final:
            final = tree.limit(max_rows, copy=True).sql(dialect=read)
        else:
            final = f"{final}\nLIMIT {max_rows}"
    return Checked(sql=final, tables=sorted(set(used)), limited=limited)


def _short(exc: Exception) -> str:
    return str(exc).splitlines()[0][:240]


_ROW_SOURCES = tuple(getattr(exp, name) for name in ("Lateral", "TableFromRows") if hasattr(exp, name))


def _check_node(node: exp.Expression) -> None:
    """Rows only come from tables, CTEs and subqueries, and only allowlisted functions are called."""
    if isinstance(node, _ROW_SOURCES):
        raise BadRequest("LATERAL and table functions are not allowed. Query tables from the catalog.")
    if isinstance(node, exp.Unnest):
        if not node.expressions or not all(isinstance(item, exp.Column) for item in node.expressions):
            raise BadRequest("UNNEST is only allowed over a column of a table.")
        return
    if isinstance(node, exp.Func) and not sql_functions.is_allowed(node):
        raise BadRequest(f"The function {sql_functions.name_of(node)}() is not allowed. Use common SQL functions only.")


def _check_real_data(tree: exp.Expression, used: list[tuple[str, str]], allowed: list[dict]) -> None:
    """Refuse queries that could return data that is not in the tables.

    The result must come from the catalog's tables: no typed-in rows (VALUES), no typed-in values as output columns, no
    output column renamed to the name of a different column, and no join between columns of unrelated types.
    """
    if not any(True for _ in tree.find_all(exp.Table)) or not used:
        raise BadRequest("The query must read from the tables, not build its own rows.")
    if any(True for _ in tree.find_all(exp.Values)):
        raise BadRequest("VALUES lists are not allowed: every row must come from a table.")

    columns: dict[tuple[str, str], dict[str, str]] = {}
    for item in allowed:
        pair = (str(item["schema_name"]).lower(), str(item["table_name"]).lower())
        columns[pair] = {str(c["name"]).lower(): coltypes.kind_of(c.get("type")) for c in item.get("columns") or []}
    known = {name for names in columns.values() for name in names}

    for select in tree.find_all(exp.Select):
        if _only_filters(select):
            continue
        for projection in select.expressions:
            inner = projection.this if isinstance(projection, exp.Alias) else projection
            if isinstance(inner, exp.Literal) or isinstance(inner, exp.Boolean):
                raise BadRequest("Return columns from the tables. Typed-in values such as " + inner.sql() + " are not data.")
            if isinstance(projection, exp.Alias) and isinstance(inner, exp.Column):
                source, alias = inner.name.lower(), projection.alias.lower()
                if alias != source and alias in known and source in known:
                    raise BadRequest(
                        f"The column {inner.name!r} is returned as {projection.alias!r}, which is the name of a different column. "
                        "Use its own name or a name that does not clash."
                    )

    _check_joins(tree, columns, used)


def _only_filters(select: exp.Select) -> bool:
    """A subquery in WHERE, HAVING, ON, EXISTS or IN only filters rows; its output is never returned."""
    node = select.parent
    while node is not None:
        if isinstance(node, (exp.Exists, exp.In, exp.Where, exp.Having, exp.Join)):
            return True
        node = node.parent
    return False


def _check_joins(tree: exp.Expression, columns: dict, used: list[tuple[str, str]]) -> None:
    aliases: dict[str, tuple[str, str]] = {}
    for table in tree.find_all(exp.Table):
        schema = (table.args["db"].name if table.args.get("db") else "").lower()
        pair = next((p for p in used if p[1] == table.name.lower() and (not schema or p[0] == schema)), None)
        if pair:
            aliases[(table.alias or table.name).lower()] = pair

    def kind(column: exp.Column) -> str:
        name = column.name.lower()
        if column.table:
            pair = aliases.get(column.table.lower())
            return columns.get(pair, {}).get(name, "other") if pair else "other"
        kinds = {columns.get(pair, {}).get(name) for pair in set(aliases.values())} - {None}
        return kinds.pop() if len(kinds) == 1 else "other"

    for node in tree.find_all(exp.EQ):
        left, right = node.left, node.right
        if isinstance(left, exp.Column) and isinstance(right, exp.Column) and not coltypes.compatible(kind(left), kind(right)):
            raise BadRequest(
                f"{left.sql()} ({kind(left)}) is compared with {right.sql()} ({kind(right)}). "
                "Join on columns that hold the same kind of value."
            )
