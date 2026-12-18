"""Cloudera Data Warehouse (Impala or Hive virtual warehouses) as a place to publish and find tables.

Publishing a dataset to CDW works without sharing an Iceberg catalog with it:

1. ImportFlow writes the rows as one Parquet file under the warehouse connection's
   object store: `<prefix>/staging/<table>/<version>/part-0.parquet`.
2. It runs, through impyla over HTTP(S):
   CREATE EXTERNAL TABLE `db`.`t__stg` LIKE PARQUET '<file>' STORED AS PARQUET LOCATION '<folder>'
   then CREATE TABLE `db`.`t` STORED AS ICEBERG AS SELECT * FROM `db`.`t__stg` (create),
   INSERT OVERWRITE / INSERT INTO `db`.`t` SELECT * FROM `db`.`t__stg` (replace / append),
   and DROP TABLE `db`.`t__stg`.
   The table is then an Iceberg table managed by the warehouse's own metastore.
3. With `publish_mode: shared_catalog` (the lakehouse's Iceberg catalog is the same Hive
   Metastore or REST catalog CDW uses), only `INVALIDATE METADATA` / `REFRESH` is run.

Finding existing tables uses SHOW TABLES, DESCRIBE and a sampled SELECT, so they can be
registered in the catalog and matched against uploads.
"""

import re

from backend import dialects
from backend.errors import BadRequest

# Tests replace this with a function (config, secrets) -> DB-API connection.
connect_factory = None
PUBLISH_MODES = ("ctas_from_parquet", "shared_catalog")


def parse_jdbc(url: str) -> dict:
    """Host, port, database, HTTP path and TLS from a CDW JDBC URL (jdbc:hive2://host:443/db;transportMode=http;httpPath=cliservice;ssl=1)."""
    match = re.match(r"^jdbc:(?:hive2|impala)://([^/;?]+)(?:/([^;?]*))?(.*)$", str(url or "").strip(), re.I)
    if not match:
        raise BadRequest("That does not look like a JDBC URL. It starts jdbc:hive2:// or jdbc:impala://.")
    hostport, database, rest = match.groups()
    host, _, port = hostport.rpartition(":") if re.search(r":\d+$", hostport) else (hostport, "", "")
    out: dict = {"host": host}
    if port:
        out["port"] = int(port)
    if database:
        out["database"] = database
    options = {k.strip().lower(): v.strip() for k, _, v in (p.partition("=") for p in re.split(r"[;?&]", rest) if "=" in p)}
    if options.get("httppath"):
        out["http_path"] = options["httppath"].strip("/")
    if "ssl" in options:
        out["use_ssl"] = options["ssl"].lower() in ("1", "true", "yes")
    if options.get("transportmode", "http" if options.get("httppath") else "binary").lower() != "http":
        raise BadRequest("This URL uses a binary transport. Use the JDBC URL of a virtual warehouse with transportMode=http.")
    return out


def _connect(config: dict, secrets: dict):
    if connect_factory is not None:
        return connect_factory(config, secrets)
    try:
        from impala.dbapi import connect
    except ImportError as exc:
        raise BadRequest("Warehouse connections need impyla. Install it with: python3 -m pip install impyla==0.24.0") from exc
    args = {
        "host": config["host"], "port": int(config.get("port") or 443), "use_http_transport": True,
        "http_path": config.get("http_path") or "cliservice", "use_ssl": bool(config.get("use_ssl", True)), "timeout": 60,
    }
    if config.get("use_ssl", True):
        args["verify_cert"] = bool(config.get("verify_ssl", True))
    auth = config.get("auth", "ldap")
    if auth == "ldap":
        if not (config.get("username") and secrets.get("password")):
            raise BadRequest("LDAP sign-in needs a user name and the workload password.")
        args.update(auth_mechanism="LDAP", user=config["username"], password=secrets["password"])
    elif auth == "jwt":
        if not secrets.get("token"):
            raise BadRequest("JWT sign-in needs a token.")
        args.update(auth_mechanism="JWT", jwt=secrets["token"])
    else:
        args["auth_mechanism"] = "NOSASL"
    try:
        return connect(**args)
    except Exception as exc:
        raise BadRequest(f"Could not connect to the warehouse: {_why(exc)}") from exc


def _why(exc: Exception) -> str:
    text = str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__
    lower = text.lower()
    if "401" in lower or "authentication" in lower or "unauthorized" in lower:
        return "sign-in was refused. Check the user name and workload password, or the token."
    if "certificate" in lower or "ssl" in lower:
        return "the TLS certificate could not be verified."
    if "timed out" in lower or "connection refused" in lower or "name or service" in lower:
        return "the host could not be reached from Cloudera AI."
    return text


class Warehouse:
    def __init__(self, config: dict, secrets: dict):
        self.config, self.secrets = config, secrets
        self.dialect = "impala" if config.get("type", "impala") == "impala" else "hive"
        self.database = config.get("database") or "default"
        if not dialects.safe_identifier(self.database):
            raise BadRequest("The database name is not a plain name.")

    def run(self, statements: list[str], fetch: bool = False) -> list:
        conn = _connect(self.config, self.secrets)
        rows: list = []
        try:
            cursor = conn.cursor()
            for statement in statements:
                cursor.execute(statement)
                if fetch:
                    rows = cursor.fetchall()
            cursor.close()
        except BadRequest:
            raise
        except Exception as exc:
            raise BadRequest(f"The warehouse refused a statement: {_why(exc)}") from exc
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return rows

    def check(self) -> list[str]:
        self.run(["SELECT 1"], fetch=True)
        return [f"Signed in to {self.config['host']} and ran SELECT 1.", f"Database {self.database} will hold published tables."]

    def q(self, name: str) -> str:
        return dialects.quote(name, self.dialect)

    def publish_statements(self, table: str, staged_folder: str, staged_file: str, mode: str) -> list[str]:
        """The statements that turn a staged Parquet file into the Iceberg table `table`."""
        if not dialects.safe_identifier(table):
            raise BadRequest("The table name is not a plain name.")
        target = f"{self.q(self.database)}.{self.q(table)}"
        stage = f"{self.q(self.database)}.{self.q(table + '__stg')}"
        quoted_file, quoted_folder = staged_file.replace("'", "''"), staged_folder.replace("'", "''")
        out = [f"DROP TABLE IF EXISTS {stage}",
               f"CREATE EXTERNAL TABLE {stage} LIKE PARQUET '{quoted_file}' STORED AS PARQUET LOCATION '{quoted_folder}'"]
        if mode == "create":
            out += [f"DROP TABLE IF EXISTS {target}", f"CREATE TABLE {target} STORED AS ICEBERG AS SELECT * FROM {stage}"]
        elif mode == "replace":
            out += [f"CREATE TABLE IF NOT EXISTS {target} STORED AS ICEBERG AS SELECT * FROM {stage} LIMIT 0",
                    f"INSERT OVERWRITE {target} SELECT * FROM {stage}"]
        else:
            out += [f"CREATE TABLE IF NOT EXISTS {target} STORED AS ICEBERG AS SELECT * FROM {stage} LIMIT 0",
                    f"INSERT INTO {target} SELECT * FROM {stage}"]
        out.append(f"DROP TABLE IF EXISTS {stage}")
        return out

    def refresh_statements(self, table: str) -> list[str]:
        target = f"{self.q(self.database)}.{self.q(table)}"
        return [f"INVALIDATE METADATA {target}"] if self.dialect == "impala" else [f"MSCK REPAIR TABLE {target}"]

    def list_tables(self) -> list[str]:
        return [str(row[0]) for row in self.run([f"SHOW TABLES IN {self.q(self.database)}"], fetch=True)]

    def describe(self, table: str) -> list[dict]:
        rows = self.run([f"DESCRIBE {self.q(self.database)}.{self.q(table)}"], fetch=True)
        return [{"name": str(r[0]), "type": str(r[1])} for r in rows if r and r[0] and not str(r[0]).startswith("#")]

    def sample(self, table: str, limit: int = 5000) -> tuple[list[str], list[tuple]]:
        conn = _connect(self.config, self.secrets)
        try:
            cursor = conn.cursor()
            cursor.execute(f"SELECT * FROM {self.q(self.database)}.{self.q(table)} LIMIT {int(limit)}")
            names = [d[0].split(".")[-1] for d in cursor.description]
            return names, cursor.fetchall()
        except BadRequest:
            raise
        except Exception as exc:
            raise BadRequest(f"Could not read {table}: {_why(exc)}") from exc
        finally:
            conn.close()


def s3a(uri: str) -> str:
    """Impala and Hive read s3:// locations as s3a://."""
    return "s3a://" + uri[5:] if uri.startswith("s3://") else uri
