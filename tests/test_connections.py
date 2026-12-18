"""Connections: S3-compatible lakehouses against a local mock (moto), CDW through a fake DB-API, SSRF rules and secrets."""

import json

import pytest

import samples
from backend import connections, db, netguard
from backend.errors import BadRequest
from backend.storage import cdw, s3
from conftest import load

ACCESS = {"access_key_id": "testing-key", "secret_access_key": "testing-secret-value"}


@pytest.fixture(scope="module")
def moto_server():
    from moto.server import ThreadedMotoServer

    from tests.helpers import free_port

    port = free_port()
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    server.start()
    yield f"http://127.0.0.1:{port}"
    server.stop()


def _bucket(endpoint: str, name: str) -> None:
    import boto3

    boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y").create_bucket(Bucket=name)


def _s3_connection(client, endpoint, bucket, **config):
    payload = {"name": f"lake-{bucket}", "role": "lakehouse", "type": "s3", "secrets": ACCESS,
               "config": {"bucket": bucket, "endpoint_url": endpoint, "internal": True, "prefix": "importflow", **config}}
    reply = client.post("/api/connections", json=payload)
    assert reply.status_code == 201, reply.text
    return reply.json()


def test_builtin_local_connections_exist_and_cannot_be_removed(client):
    items = {c["id"]: c for c in client.get("/api/connections").json()["connections"]}
    assert items["local"]["role"] == "lakehouse" and items["local-warehouse"]["storage_id"] == "local"
    assert client.delete("/api/connections/local").status_code == 400
    assert client.patch("/api/connections/local", json={"disabled": True}).status_code == 400
    choices = client.get("/api/connection-choices").json()
    assert choices["defaults"] == {"lakehouse": "local", "warehouse": "local-warehouse"}


def test_minio_preset_path_style_with_endpoint_override(client, moto_server, files):
    _bucket(moto_server, "minio-bucket")
    made = _s3_connection(client, moto_server, "minio-bucket", preset="minio")
    assert made["config"]["addressing_style"] == "path" and made["config"]["checksum"] == "when_required"
    assert made["secrets_set"] == {"access_key_id": True, "secret_access_key": True, "session_token": False, "catalog_token": False, "catalog_credential": False}
    assert "testing-secret-value" not in json.dumps(made)
    with db.connect() as conn:
        stored = conn.execute("SELECT secrets FROM connections WHERE id = ?", (made["id"],)).fetchone()[0]
    assert "testing-secret-value" not in stored and "enc:v1:" in stored

    tested = client.post(f"/api/connections/{made['id']}/test", json={"write": True}).json()
    assert tested["ok"], tested
    assert any("probe" in step for step in tested["steps"]) and any("Iceberg catalog" in step for step in tested["steps"])

    table = load(client, samples.customers_csv(files), name="Customers", warehouse_id=_warehouse_on(client, made["id"]))["dataset"]
    assert table["tables"][0]["location"].startswith("s3://minio-bucket/importflow/warehouse")
    assert client.get(f"/api/datasets/{table['id']}/preview").json()["rows"][0][0] == "C-1001"
    rows = client.post("/api/query", json={"sql": "SELECT count(*) FROM customers"}).json()["rows"]
    assert rows == [[8]]

    document = load(client, samples.invoice_pdf(files), name="Invoice", lakehouse_id=made["id"])["dataset"]
    obj = document["document"]["object"]
    assert obj["uri"].startswith("s3://minio-bucket/importflow/raw/")
    import boto3

    head = boto3.client("s3", endpoint_url=moto_server, region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y").head_object(
        Bucket="minio-bucket", Key="importflow/" + obj["key"])
    assert head["Metadata"]["sha256"] == obj["sha256"] and head["Metadata"]["original-filename"] == "invoice.pdf"
    assert head["ContentType"] == "application/pdf"
    raw = client.get(f"/api/datasets/{document['id']}/raw")
    assert raw.content.startswith(b"%PDF")


def _warehouse_on(client, lakehouse_id: str) -> str:
    """A local warehouse whose storage is the given lakehouse (DuckDB over Iceberg on S3)."""
    with db.connect() as conn:
        conn.execute("UPDATE connections SET storage_id = ? WHERE id = 'local-warehouse'", (lakehouse_id,))
    return "local-warehouse"


def test_aws_preset_with_path_override_sse_and_multipart(client, moto_server, files, monkeypatch):
    _bucket(moto_server, "aws-bucket")
    made = _s3_connection(client, moto_server, "aws-bucket", preset="aws-s3", addressing_style="path", sse="AES256",
                          multipart_threshold_mb=5, multipart_chunk_mb=5)
    assert made["config"]["checksum"] == "when_supported" and made["config"]["sse"] == "AES256"
    store = connections.store_for(connections.record(made["id"]))
    big = files / "big.bin"
    big.write_bytes(b"0123456789abcdef" * (700 * 1024))  # 11 MB, so three multipart parts
    from backend.storage.objects import sha256_file

    digest = sha256_file(big)
    stored = store.put_file("raw/aa/big.bin", big, "application/octet-stream", {"sha256": digest})
    assert stored.sha256 == digest and stored.size == big.stat().st_size
    assert "-" in stored.etag  # a multipart ETag
    head = store.client().head_object(Bucket="aws-bucket", Key="importflow/raw/aa/big.bin")
    assert head["ServerSideEncryption"] == "AES256"
    client_config = store.client().meta.config
    assert client_config.s3["addressing_style"] == "path"


def test_virtual_addressing_and_vendor_presets_are_configured(client, monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_CONNECTION_HOSTS", "objects.example.com")
    monkeypatch.setattr(netguard, "_addresses", lambda host, port: [__import__("ipaddress").ip_address("203.0.113.10")])
    made = client.post("/api/connections", json={"name": "aws", "role": "lakehouse", "type": "s3", "secrets": ACCESS,
                                                  "config": {"bucket": "my-bucket", "region": "eu-west-2"}}).json()
    store = connections.store_for(connections.record(made["id"]))
    assert store.client().meta.config.s3["addressing_style"] == "virtual"
    assert store.iceberg()[1]["s3.force-virtual-addressing"] == "true"
    for preset in ("dell-objectscale", "vast"):
        reply = client.post("/api/connections", json={"name": preset, "role": "lakehouse", "type": "s3", "secrets": ACCESS,
                                                       "config": {"bucket": "b1", "preset": preset, "endpoint_url": "https://objects.example.com:9021"}})
        assert reply.status_code == 201, reply.text
        assert reply.json()["config"]["addressing_style"] == "path"
    missing = client.post("/api/connections", json={"name": "m", "role": "lakehouse", "type": "s3", "config": {"bucket": "b2", "preset": "minio"}})
    assert missing.status_code == 400 and "endpoint" in missing.json()["detail"]
    presets = client.get("/api/connections/presets").json()
    assert set(presets["s3"]) >= {"aws-s3", "minio", "dell-objectscale", "vast"}


def test_secrets_rotate_clear_and_are_never_returned(client, monkeypatch):
    monkeypatch.setattr(netguard, "_addresses", lambda host, port: [__import__("ipaddress").ip_address("203.0.113.10")])
    made = client.post("/api/connections", json={"name": "rot", "role": "lakehouse", "type": "s3", "secrets": ACCESS,
                                                  "config": {"bucket": "bkt"}}).json()
    rotated = client.patch(f"/api/connections/{made['id']}", json={"secrets": {"secret_access_key": "new-secret-value"}, "clear_secrets": ["session_token"]})
    assert rotated.status_code == 200 and "new-secret-value" not in rotated.text
    assert connections.secrets_of(connections.record(made["id"]))["secret_access_key"] == "new-secret-value"
    assert client.post("/api/connections", json={"name": "bad", "role": "lakehouse", "type": "s3", "secrets": {"password": "x"},
                                                  "config": {"bucket": "bkt"}}).status_code == 400
    disabled = client.patch(f"/api/connections/{made['id']}", json={"disabled": True}).json()
    assert disabled["disabled"] is True
    assert "rot" not in [c["name"] for c in client.get("/api/connection-choices").json()["lakehouse"]]
    entries = client.get("/api/audit?action=connection.update").json()["entries"]
    assert entries and "new-secret-value" not in json.dumps(entries)
    assert client.delete(f"/api/connections/{made['id']}").status_code == 204


@pytest.mark.parametrize("url,internal,why", [
    ("https://169.254.169.254", True, "link-local"),
    ("https://10.0.0.5", False, "internal address"),
    ("http://objects.example.com", False, "https://"),
    ("https://user:pw@objects.example.com", False, "no user name"),
    ("https://127.0.0.1:22", False, "Port 22"),
    ("ftp://objects.example.com", True, "endpoint must start"),
])
def test_endpoints_are_ssrf_safe(url, internal, why, monkeypatch):
    def resolve(host, port):
        import ipaddress

        return [ipaddress.ip_address(host if host[0].isdigit() else "203.0.113.10")]

    monkeypatch.setattr(netguard, "_addresses", resolve)
    with pytest.raises(BadRequest) as caught:
        netguard.check_url(url, internal)
    assert why in str(caught.value)


def test_internal_endpoints_need_the_admin_flag(monkeypatch):
    netguard.check_url("http://127.0.0.1:9000", True)
    with pytest.raises(BadRequest):
        netguard.check_url("https://127.0.0.1:9000", False)
    monkeypatch.setenv("IMPORTFLOW_CONNECTION_HOSTS", "127.0.0.1")
    netguard.check_url("https://127.0.0.1:9000", False)


class FakeCursor:
    def __init__(self, log):
        self.log, self.description, self.rows = log, [], []

    def execute(self, sql):
        self.log.append(sql)
        if sql.startswith("SHOW TABLES"):
            self.rows = [("sales",), ("customers",)]
        elif sql.startswith("DESCRIBE"):
            self.rows = [("customer_id", "string", ""), ("name", "string", ""), ("city", "string", "")]
        elif sql.startswith("SELECT * FROM"):
            self.description = [("customers.customer_id",), ("customers.name",), ("customers.city",)]
            self.rows = [(c[0], c[1], c[2]) for c in samples.CUSTOMERS]
        else:
            self.rows = [(1,)]

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakeConnection:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return FakeCursor(self.log)

    def close(self):
        pass


def test_cdw_publish_register_and_match(client, moto_server, files, monkeypatch):
    _bucket(moto_server, "cdw-bucket")
    log: list[str] = []
    monkeypatch.setattr(cdw, "connect_factory", lambda config, secrets: FakeConnection(log))
    lake = _s3_connection(client, moto_server, "cdw-bucket", preset="minio")
    jdbc = "jdbc:impala://localhost:443/sales_db;transportMode=http;httpPath=cliservice;ssl=1"
    made = client.post("/api/connections", json={"name": "cdw", "role": "warehouse", "type": "impala", "storage_id": lake["id"],
                                                  "secrets": {"password": "pw-123456"},
                                                  "config": {"host": jdbc, "username": "svc", "internal": True}})
    assert made.status_code == 201, made.text
    warehouse = made.json()
    assert (warehouse["config"]["host"], warehouse["config"]["database"], warehouse["config"]["http_path"]) == ("localhost", "sales_db", "cliservice")
    assert client.post(f"/api/connections/{warehouse['id']}/test").json()["ok"]

    published = load(client, samples.customers_csv(files), name="Customers", warehouse_id=warehouse["id"])["dataset"]
    assert published["tables"][0]["cdw"] == {"database": "sales_db", "table": "customers", "mode": "ctas_from_parquet", "statements": 5}
    assert any("LIKE PARQUET 's3a://cdw-bucket/importflow/staging/customers/" in s for s in log)
    assert any(s.startswith("CREATE TABLE `sales_db`.`customers` STORED AS ICEBERG AS SELECT") for s in log)

    browsed = client.get(f"/api/connections/{warehouse['id']}/browse").json()
    assert [t["identifier"] for t in browsed["tables"]] == ["sales", "customers"]
    registered = client.post(f"/api/connections/{warehouse['id']}/register", json={"identifier": "customers", "name": "CDW customers"})
    assert registered.status_code == 201, registered.text
    reg = registered.json()
    assert reg["origin"] == "registered"
    preview = client.get(f"/api/datasets/{reg['id']}/preview").json()
    assert preview["rows"][0][0] == "C-1001"
    links = client.get("/api/relationships").json()["relationships"]
    between = [l for l in links if {l["a"]["dataset_id"], l["b"]["dataset_id"]} == {reg["id"], published["id"]}]
    assert {"similar", "foreign_key"} <= {l["kind"] for l in between}


def test_registering_an_existing_iceberg_table_and_importing_an_object(client, moto_server, files):
    _bucket(moto_server, "reg-bucket")
    lake = _s3_connection(client, moto_server, "reg-bucket", preset="minio")
    from backend.storage import iceberg
    import pyarrow as pa

    record = connections.record(lake["id"])
    iceberg.write(connections.catalog_for(record), "importflow", "legacy_sales", pa.table({"customer_id": ["C-1001", "C-1002", "C-1003", "C-1004", "C-1005"], "total": [5.0, 7.5, 1.0, 2.0, 3.0]}), "create")
    store = connections.store_for(record)
    store.put_file("landing/customers.csv", samples.customers_csv(files), "text/csv", {})
    browsed = client.get(f"/api/connections/{lake['id']}/browse").json()
    assert {"identifier": "importflow.legacy_sales", "registered": False} in browsed["tables"]
    assert any(o["key"] == "landing/customers.csv" for o in browsed["objects"])
    reg = client.post(f"/api/connections/{lake['id']}/register", json={"identifier": "importflow.legacy_sales"}).json()
    assert reg["origin"] == "registered" and reg["tables"][0]["identifier"] == "importflow.legacy_sales"
    imported = client.post(f"/api/connections/{lake['id']}/register", json={"kind": "object", "key": "landing/customers.csv"})
    assert imported.status_code == 201, imported.text
    assert imported.json()["rows"] == 8
    links = client.get("/api/relationships").json()["relationships"]
    assert any(l["kind"] == "foreign_key" and l["a"]["dataset_id"] in (reg["id"], imported.json()["id"]) for l in links), links


def test_s3_errors_are_explained(moto_server):
    store = s3.S3Store({"bucket": "no-such-bucket", "endpoint_url": moto_server, "addressing_style": "path", "region": "us-east-1"}, ACCESS)
    with pytest.raises(BadRequest) as caught:
        store.check()
    assert "does not exist" in str(caught.value)
