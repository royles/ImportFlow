"""The SQL guard, per dialect: one SELECT, known tables, no file or system access, a row limit."""

import unittest

from backend import sql_guard
from backend.errors import BadRequest

ALLOWED = [{"schema_name": "sales", "table_name": "orders"}, {"schema_name": "sales", "table_name": "stores"}]


def check(sql, dialect, schema="sales", catalog="", rows=100):
    return sql_guard.check(sql, dialect, ALLOWED, schema, catalog, rows)


class GuardTests(unittest.TestCase):
    def test_valid_select_gets_a_limit_in_every_dialect(self):
        for dialect in ("hive", "impala", "duckdb"):
            out = check("SELECT region, SUM(amount) FROM sales.orders o JOIN stores s ON o.id = s.id GROUP BY 1", dialect)
            self.assertIn("LIMIT 100", out.sql.upper(), dialect)
            self.assertTrue(out.limited)

    def test_an_existing_limit_is_kept(self):
        out = check("SELECT * FROM orders LIMIT 10", "impala")
        self.assertIn("LIMIT 10", out.sql.upper())
        self.assertFalse(out.limited)

    def test_cte_and_union_are_allowed(self):
        check("WITH t AS (SELECT * FROM orders) SELECT * FROM t", "hive")
        check("SELECT id FROM orders UNION ALL SELECT id FROM stores", "impala")

    def test_impala_and_trino_specific_syntax_parses(self):
        check("SELECT trunc(order_date, 'MONTH') AS m, COUNT(*) FROM orders GROUP BY 1", "impala")
        check("SELECT date_trunc('month', order_date) AS m, approx_distinct(id) FROM orders GROUP BY 1", "hive")

    def test_writes_and_ddl_are_refused(self):
        for sql in (
            "DROP TABLE orders",
            "DELETE FROM orders",
            "INSERT INTO orders VALUES (1)",
            "CREATE TABLE x AS SELECT * FROM orders",
            "UPDATE orders SET a = 1",
            "TRUNCATE TABLE orders",
            "SET x = 1",
        ):
            for dialect in ("hive", "impala"):
                with self.assertRaises(BadRequest, msg=f"{dialect}: {sql}"):
                    check(sql, dialect)

    def test_several_statements_are_refused(self):
        with self.assertRaises(BadRequest):
            check("SELECT 1 FROM orders; SELECT 2 FROM orders", "hive")

    def test_unknown_tables_are_refused(self):
        for sql in ("SELECT * FROM secrets", "SELECT * FROM other.orders", "SELECT * FROM information_schema.tables"):
            with self.assertRaises(BadRequest, msg=sql):
                check(sql, "impala")

    def test_unknown_tables_in_subqueries_are_refused(self):
        with self.assertRaises(BadRequest):
            check("SELECT * FROM orders WHERE id IN (SELECT id FROM secrets)", "hive")

    def test_a_cte_name_is_not_mistaken_for_a_table(self):
        check("WITH recent AS (SELECT * FROM orders) SELECT * FROM recent", "impala")

    def test_empty_and_unparseable_sql_is_refused(self):
        for sql in ("", "   ", "SELEC nonsense FROM"):
            with self.assertRaises(BadRequest):
                check(sql, "hive")


class FileAndSystemAccessTests(unittest.TestCase):
    """Table functions, LATERAL and unlisted functions read files, URLs and settings in DuckDB and Trino."""

    REFUSED = [
        ("SELECT id, content FROM orders, LATERAL read_text('/proc/self/environ')", "duckdb"),
        ("SELECT id, file FROM orders, LATERAL glob('/workspace/*')", "duckdb"),
        ("SELECT * FROM orders, LATERAL read_csv('http://169.254.169.254/latest/meta-data/')", "duckdb"),
        ("SELECT * FROM orders CROSS JOIN LATERAL read_json('/etc/passwd')", "duckdb"),
        ("SELECT * FROM orders JOIN read_text('/etc/hostname') ON true", "duckdb"),
        ("SELECT * FROM orders, (SELECT * FROM read_text('/etc/hostname')) t", "duckdb"),
        ("SELECT * FROM orders WHERE id IN (SELECT id FROM read_parquet('/tmp/x.parquet'))", "duckdb"),
        ("SELECT * FROM glob('/tmp/*')", "duckdb"),
        ("SELECT * FROM '/etc/passwd'", "duckdb"),
        ("SELECT getenv('CDW_PASSWORD') AS region FROM orders", "duckdb"),
        ("SELECT current_setting('home_directory') AS region FROM orders", "duckdb"),
        ("SELECT region FROM orders WHERE region = getenv('HOME')", "duckdb"),
        ("SELECT * FROM orders, LATERAL (SELECT * FROM stores) s", "duckdb"),
        ("SELECT * FROM orders CROSS JOIN UNNEST((SELECT list(file) FROM glob('/*'))) t(x)", "duckdb"),
        ("SELECT * FROM orders CROSS JOIN LATERAL TABLE(system.query(query => 'SELECT 1'))", "hive"),
        ("SELECT * FROM orders, LATERAL system.query('SELECT 1')", "hive"),
        ("SELECT * FROM TABLE(system.query(query => 'SELECT 1'))", "hive"),
        ("SELECT * FROM orders LATERAL VIEW explode(tags) t AS tag", "impala"),
        ("SELECT made_up_function(region) AS region FROM orders", "hive"),
    ]

    def test_file_url_and_system_access_is_refused(self):
        for sql, dialect in self.REFUSED:
            with self.assertRaises(BadRequest, msg=f"{dialect}: {sql}"):
                check(sql, dialect)

    def test_common_functions_still_pass(self):
        for sql, dialect in (
            ("SELECT date_trunc('month', order_date) AS m, approx_distinct(id), count_if(amount > 1), try(date_parse(d, '%Y')) FROM orders GROUP BY 1", "hive"),
            ("SELECT date_format(order_date, '%Y-%m') AS m, format_datetime(order_date, 'yyyy') AS y, try_cast(amount AS DOUBLE) FROM orders", "hive"),
            ("SELECT trunc(order_date, 'MM') AS m, ndv(id), zeroifnull(amount), from_timestamp(order_date, 'yyyy-MM'), months_add(order_date, 1) FROM orders GROUP BY 1, 4, 5", "impala"),
            ("SELECT strftime(order_date, '%Y-%m') AS m, try_strptime(d, '%Y'), date_diff('day', a, b), coalesce(region, 'x') FROM orders", "duckdb"),
            ("SELECT region, ROW_NUMBER() OVER (PARTITION BY region ORDER BY amount DESC) AS n, CASE WHEN amount > 1 THEN 'big' END AS band FROM orders", "hive"),
            ("SELECT EXTRACT(YEAR FROM order_date) AS y, CAST(amount AS DOUBLE) AS a, lower(region) || upper(region) AS r FROM orders", "duckdb"),
            ("SELECT tag FROM orders CROSS JOIN UNNEST(tags) AS t(tag)", "hive"),
        ):
            check(sql, dialect)



TYPED = [
    {"schema_name": "sales", "table_name": "cars", "columns": [{"name": "vin", "type": "varchar"}, {"name": "price", "type": "double"}, {"name": "owner_id", "type": "bigint"}]},
    {"schema_name": "sales", "table_name": "owners", "columns": [{"name": "id", "type": "bigint"}, {"name": "email", "type": "varchar"}]},
]


class RealDataTests(unittest.TestCase):
    def run_check(self, sql, dialect="hive"):
        return sql_guard.check(sql, dialect, TYPED, "sales", "", 100)

    def test_real_columns_and_joins_pass(self):
        self.run_check("SELECT c.vin, o.email AS owner_email, SUM(c.price) AS total FROM cars c JOIN owners o ON c.owner_id = o.id GROUP BY 1, 2")

    def test_typed_in_values_are_refused(self):
        for sql in ("SELECT 'WVWZZZ' AS vin FROM cars", "SELECT vin, 42 AS price FROM cars", "SELECT * FROM (VALUES ('a')) AS t(vin)", "SELECT 1"):
            with self.assertRaises(BadRequest, msg=sql):
                self.run_check(sql)

    def test_aggregates_and_labels_derived_from_data_pass(self):
        self.run_check("SELECT CASE WHEN price > 10 THEN 'high' ELSE 'low' END AS band, COUNT(*) AS cars FROM cars GROUP BY 1")

    def test_filter_subqueries_may_select_constants(self):
        self.run_check("SELECT vin FROM cars c WHERE EXISTS (SELECT 1 FROM owners o WHERE o.id = c.owner_id)")

    def test_a_column_renamed_as_another_column_is_refused(self):
        with self.assertRaisesRegex(BadRequest, "different column"):
            self.run_check("SELECT o.email AS vin FROM owners o")

    def test_a_join_on_unrelated_types_is_refused(self):
        with self.assertRaisesRegex(BadRequest, "same kind of value"):
            self.run_check("SELECT c.vin FROM cars c JOIN owners o ON c.vin = o.id")
        with self.assertRaisesRegex(BadRequest, "same kind of value"):
            self.run_check("SELECT vin FROM cars JOIN owners ON vin = owners.id")


class DuckDBLockdownTests(unittest.TestCase):
    def test_the_query_engine_cannot_read_files_or_change_settings(self):
        import tempfile

        from backend import engine

        allowed = tempfile.mkdtemp()
        conn = engine.connect([allowed])
        for sql in ("SELECT * FROM read_text('/etc/passwd')", "SELECT * FROM read_csv('/etc/hosts')",
                    f"SELECT * FROM read_text('{allowed}/../../etc/passwd')", "SET enable_external_access = true",
                    "INSTALL httpfs", "ATTACH '/tmp/other.db'"):
            with self.assertRaises(Exception, msg=sql):
                conn.execute(sql).fetchall()


if __name__ == "__main__":
    unittest.main()
