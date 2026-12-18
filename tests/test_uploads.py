"""Chunked uploads, analysis, commit routing, versions, validation, preview, downloads and guarded queries."""

import hashlib
import json

import samples
from conftest import commit, load, upload


def test_chunked_upload_in_order_with_retries_and_checksum(client, files):
    data = samples.customers_csv(files).read_bytes() * 1
    started = client.post("/api/uploads", json={"filename": "../../etc/customers.csv", "size": len(data)})
    assert started.status_code == 201
    info = started.json()
    assert info["filename"] == "customers.csv"  # only a label; staging uses the server's id
    half = len(data) // 2
    assert client.put(f"/api/uploads/{info['id']}/chunks/1", content=data[half:]).status_code == 400  # out of order
    assert client.put(f"/api/uploads/{info['id']}/chunks/0", content=data[:half]).json()["next_chunk"] == 1
    assert client.put(f"/api/uploads/{info['id']}/chunks/0", content=data[:half]).json()["received"] == half  # a retry is ignored
    early = client.post(f"/api/uploads/{info['id']}/complete", json={})
    assert early.status_code == 400 and "Send chunk 1" in early.json()["detail"]
    client.put(f"/api/uploads/{info['id']}/chunks/1", content=data[half:])
    wrong = client.post(f"/api/uploads/{info['id']}/complete", json={"sha256": "0" * 64})
    assert wrong.status_code == 400
    done = client.post(f"/api/uploads/{info['id']}/complete", json={"sha256": hashlib.sha256(data).hexdigest()})
    assert done.status_code == 200, done.text
    assert done.json()["analysis"]["kind"] == "structured"


def test_limits_and_types_are_checked_before_any_data(client, monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_MAX_UPLOAD_MB", "1")
    assert client.post("/api/uploads", json={"filename": "big.csv", "size": 5 * 1024 * 1024}).status_code == 400
    assert client.post("/api/uploads", json={"filename": "tool.exe", "size": 10}).status_code == 400
    assert client.post("/api/uploads", json={"filename": "empty.csv", "size": 0}).status_code == 400
    assert client.get("/api/uploads/..%2F..%2Fsecret").status_code == 404
    assert client.get("/api/uploads/u..%2F..%2Fx").status_code == 404
    assert client.get("/api/uploads/u0000000000000000").status_code == 404


def test_structured_upload_becomes_an_iceberg_table_with_profile_and_raw_copy(client, files, data_dir):
    result = load(client, samples.customers_csv(files), name="Customers")
    dataset = result["dataset"]
    assert dataset["kind"] == "structured" and dataset["rows"] == 8
    table = dataset["tables"][0]
    assert table["identifier"] == "importflow.customers" and table["location"]
    detail = client.get(f"/api/datasets/{dataset['id']}").json()
    assert detail["profile"]["customers"]["columns"][0]["name"] == "customer_id"
    assert detail["versions"][0]["object"]["key"].startswith("raw/")
    preview = client.get(f"/api/datasets/{dataset['id']}/preview").json()
    assert preview["rows"][0][:2] == ["C-1001", "Acme Corp"]
    raw = client.get(f"/api/datasets/{dataset['id']}/raw")
    assert raw.status_code == 200 and raw.content.startswith(b"customer_id")
    assert "attachment" in raw.headers["content-disposition"]


def test_multi_sheet_workbook_with_column_edits_and_sheet_choice(client, files):
    analysed = upload(client, samples.orders_xlsx(files))
    sheets = analysed["analysis"]["sheets"]
    orders = next(s for s in sheets if s["name"] == "Orders")
    orders["columns"][3]["type"] = "VARCHAR"
    orders["columns"][4]["include"] = False
    orders["columns"][0]["name"] = "Order Number"
    result = commit(client, analysed["id"], name="Orders", sheets=[orders, {"name": "Products", "include": False}])
    tables = result["dataset"]["tables"]
    assert [t["name"] for t in tables] == ["orders"]
    assert [c["name"] for c in tables[0]["columns"]] == ["order_number", "customer_id", "order_date", "amount"]
    assert tables[0]["columns"][3]["type"] == "string"


def test_replace_and_append_make_versions(client, files):
    first = load(client, samples.customers_csv(files), name="Customers")["dataset"]
    extra = samples.customers_csv(files, "more.csv", [("C-2001", "Nakatomi", "Hull", "n@example.com")])
    appended = load(client, extra, mode="append", dataset_id=first["id"])
    assert appended["version"] == 2 and appended["dataset"]["rows"] == 9
    replaced = load(client, extra, mode="replace", dataset_id=first["id"])
    assert replaced["version"] == 3 and replaced["dataset"]["rows"] == 1
    versions = client.get(f"/api/datasets/{first['id']}").json()["versions"]
    assert [v["mode"] for v in versions] == ["replace", "append", "create"]


def test_validation_rules_warn_or_reject(client, files):
    analysed = upload(client, samples.orders_xlsx(files))
    orders = next(s for s in analysed["analysis"]["sheets"] if s["name"] == "Orders")
    orders["rules"] = [{"column": "amount", "rule": "max", "value": 500}, {"column": "order_id", "rule": "unique"},
                       {"column": "customer_id", "rule": "pattern", "value": "^C-\\d{4}$"}]
    rejected = client.post(f"/api/uploads/{analysed['id']}/commit", json={"name": "Orders", "sheets": [orders], "on_validation_fail": "reject"})
    assert rejected.status_code == 400 and "amount max" in rejected.json()["detail"]
    warned = commit(client, analysed["id"], name="Orders", sheets=[orders, {"name": "Products", "include": False}])
    results = {r["rule"]: r for r in warned["validation"]["Orders"]["results"]}
    assert not results["max"]["passed"] and results["unique"]["passed"] and results["pattern"]["passed"]


def test_pdf_goes_to_the_lakehouse_with_metadata_tables(client, files, data_dir):
    result = load(client, samples.invoice_pdf(files), name="Invoice")
    dataset = result["dataset"]
    assert dataset["kind"] == "unstructured"
    assert {t["name"] for t in dataset["tables"]} == {"invoice__documents", "invoice__pages"}
    obj = dataset["document"]["object"]
    assert obj["key"].startswith(f"raw/{obj['sha256'][:2]}/{obj['sha256']}/") and obj["key"].endswith("invoice.pdf")
    assert (data_dir / "lakehouse" / "local" / obj["key"]).is_file()
    docs = client.get(f"/api/datasets/{dataset['id']}/preview?table=documents").json()
    row = dict(zip([c["name"] for c in docs["columns"]], docs["rows"][0]))
    assert (row["title"], row["page_count"], row["language"], row["needs_ocr"]) == ("Invoice INV-2001", 2, "en", False)
    text = client.get(f"/api/datasets/{dataset['id']}/text").json()
    assert len(text["pages"]) == 2 and "Acme Corp" in text["pages"][0]["text"]
    scanned = load(client, samples.scanned_pdf(files), name="Scan")["dataset"]
    assert scanned["document"]["needs_ocr"] is True


def test_identical_files_are_stored_once_and_flagged(client, files):
    path = samples.invoice_pdf(files)
    load(client, path, name="Invoice")
    analysed = upload(client, path)
    assert analysed["analysis"]["suggestions"]["identical"][0]["name"] == "Invoice"
    second = commit(client, analysed["id"], name="Invoice copy")
    assert second["dataset"]["document"]["object"]["key"]
    links = client.get("/api/relationships").json()["relationships"]
    assert any(l["kind"] == "duplicate" and l["confidence"] == 1.0 for l in links)


def test_query_is_read_only_and_limited_to_catalog_tables(client, files):
    load(client, samples.customers_csv(files), name="Customers")
    ok = client.post("/api/query", json={"sql": "SELECT city, count(*) AS n FROM customers GROUP BY city ORDER BY n DESC, city", "max_rows": 3})
    assert ok.status_code == 200, ok.text
    assert ok.json()["row_count"] == 3 and ok.json()["limited"]
    for sql in ("DROP TABLE customers", "SELECT * FROM read_csv('/etc/passwd')", "SELECT * FROM other_table",
                "COPY customers TO '/tmp/x.csv'", "SELECT 1; SELECT 2", "SELECT * FROM read_parquet('/tmp/*.parquet')",
                "ATTACH '/tmp/x.db'", "SELECT getenv('HOME')"):
        reply = client.post("/api/query", json={"sql": sql})
        assert reply.status_code == 400, (sql, reply.text)
    tables = client.get("/api/query/tables").json()["tables"]
    assert tables[0]["table"] == "customers"


def test_csv_download_escapes_formulas(client, files):
    path = files / "risky.csv"
    path.write_text("name,note\nA,=HYPERLINK(\"http://x\")\nB,+1\nC,ok\n")
    dataset = load(client, path, name="Risky")["dataset"]
    body = client.get(f"/api/datasets/{dataset['id']}/download").text
    assert "'=HYPERLINK" in body and "'+1" in body
    parquet = client.get(f"/api/datasets/{dataset['id']}/download?format=parquet")
    assert parquet.content[:4] == b"PAR1"


def test_one_shot_import_and_manifest(client, files):
    reply = client.post("/api/datasets/import", files={"file": ("customers.csv", samples.customers_csv(files).read_bytes())}, data={"name": "Customers"})
    assert reply.status_code == 201, reply.text
    manifest = client.get("/api/contract/manifest").json()
    assert manifest["spec"] == "importflow.manifest/v1"
    entry = manifest["datasets"][0]
    assert entry["tables"][0]["iceberg"]["identifier"] == "importflow.customers"
    assert entry["tables"][0]["iceberg"]["metadata_location"].endswith(".metadata.json")


def test_manifest_is_written_into_the_lakehouse(client, files, data_dir):
    load(client, samples.customers_csv(files), name="Customers")
    written = json.loads((data_dir / "lakehouse" / "local" / "_importflow" / "manifest.json").read_text())
    assert written["spec"] == "importflow.manifest/v1" and written["datasets"][0]["name"] == "Customers"


def test_health_meta_and_flow_service(client):
    assert client.get("/api/health").json()["status"] == "ok"
    meta = client.get("/api/meta").json()
    assert ".xlsx" in meta["extensions"] and meta["chunk_bytes"] > 0
    service = client.get("/.well-known/flow-service.json").json()
    assert service["kind"] == "importflow" and any(p["capability"] == "data.query" for p in service["provides"])
    needs = {n["capability"]: n for n in service["needs"]}
    assert set(needs) == {"llm.chat", "llm.vision", "speech.transcribe", "storage.lakehouse", "storage.warehouse"}
    assert needs["llm.chat"]["configured"] is False and needs["llm.chat"]["required"] is False and needs["llm.chat"]["configure"]["write"] == "PUT /api/models"
    assert needs["storage.lakehouse"]["required"] and needs["storage.lakehouse"]["configured"] and not needs["storage.warehouse"]["configured"]


def test_delete_with_purge_drops_tables(client, files):
    dataset = load(client, samples.customers_csv(files), name="Customers")["dataset"]
    assert client.delete(f"/api/datasets/{dataset['id']}?purge=true").status_code == 204
    assert client.get(f"/api/datasets/{dataset['id']}").status_code == 404
    again = load(client, samples.customers_csv(files), name="Customers")["dataset"]
    assert again["rows"] == 8
