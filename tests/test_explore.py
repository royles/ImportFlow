"""The table explorer's two helpers: common values of a column, and the SQL the question builder writes."""

import samples
from conftest import load


def table_of(client, files):
    load(client, samples.customers_csv(files), name="Customers")
    return next(t for t in client.get("/api/query/tables").json()["tables"] if t["table"] == "customers")


def test_tables_say_what_kind_each_column_is_and_how_many_rows(client, files):
    table = table_of(client, files)
    assert table["rows"] and {c["kind"] for c in table["columns"]} == {"text"}


def test_common_values_and_range_of_a_column(client, files):
    table_of(client, files)
    out = client.get("/api/query/values", params={"table": "customers", "column": "city"}).json()
    assert out["values"][0][1] >= out["values"][-1][1] and out["stats"]["total"] == out["stats"]["non_null"] + 0
    assert client.get("/api/query/values", params={"table": "customers", "column": "nope"}).status_code == 400
    assert client.get("/api/query/values", params={"table": "missing", "column": "city"}).status_code == 400


def test_the_builder_writes_sql_that_runs(client, files):
    load(client, samples.orders_xlsx(files), name="Orders")
    tables = {t["table"]: t for t in client.get("/api/query/tables").json()["tables"]}
    orders = next(name for name in tables if name.endswith("__orders"))
    assert {c["name"]: c["kind"] for c in tables[orders]["columns"]}["amount"] == "numeric"

    def build(**form):
        reply = client.post("/api/query/builder", json={"table": orders, **form})
        assert reply.status_code == 200, reply.text
        return reply.json()["sql"]

    by_product = build(aggregate="sum", measure="amount", dimension="product")
    assert 'SUM("amount")' in by_product and "GROUP BY 1" in by_product
    for sql in (by_product, build(aggregate="count", dimension="order_date", grain="month"), build(aggregate="count_distinct", measure="customer_id"), build()):
        assert client.post("/api/query", json={"sql": sql}).status_code == 200, sql
    assert client.post("/api/query/builder", json={"table": orders, "aggregate": "sum", "measure": "product"}).status_code == 400
    assert client.post("/api/query/builder", json={"table": orders, "dimension": "product", "grain": "month"}).status_code == 400
    assert client.post("/api/query/builder", json={"table": orders, "aggregate": "median", "measure": "amount"}).status_code == 400
