"""Each supported format with a sample file: detection, header rows, types, and document extraction."""

from pathlib import Path

import pytest

import samples
from backend import classify, formats, infer
from backend.errors import BadRequest


def test_csv_is_structured_with_typed_columns(files):
    path = samples.customers_csv(files)
    found = classify.classify(path, path.name)
    assert (found["format"], found["kind"]) == ("delimited", "structured")
    sheet = formats.get("delimited").read(path, {})[0]
    assert sheet.header == ["customer_id", "name", "city", "email"]
    assert sheet.total_rows == len(samples.CUSTOMERS)


def test_tsv_and_semicolon_files_are_split_on_their_delimiter(files):
    tsv = files / "prices.tsv"
    tsv.write_text("item\tprice\nA\t1.5\nB\t2.25\nC\t3\n")
    semi = files / "eu.csv"
    semi.write_text("name;amount\nx;1,5\ny;2,0\nz;3,25\n")
    assert formats.get("delimited").read(tsv, {})[0].header == ["item", "price"]
    assert formats.get("delimited").read(semi, {})[0].header == ["name", "amount"]


def test_xlsx_reads_every_sheet_and_finds_the_header_below_a_title(files):
    path = samples.orders_xlsx(files)
    sheets = {s.name: s for s in formats.get("xlsx").read(path, {})}
    assert set(sheets) == {"Orders", "Products"}
    orders = sheets["Orders"]
    assert orders.header_row == 2
    assert orders.header[:2] == ["order_id", "customer_id"]
    assert orders.total_rows == len(samples.ORDERS)
    types = {name: infer.infer_column(orders.table.column(f"c{i}").to_pylist())["type"] for i, name in enumerate(orders.header)}
    assert types == {"order_id": "VARCHAR", "customer_id": "VARCHAR", "order_date": "DATE", "amount": "DOUBLE", "product": "VARCHAR"}
    assert infer.infer_column(sheets["Products"].table.column("c2").to_pylist())["type"] == "BOOLEAN"


def test_xls_and_ods_workbooks(files):
    xls = samples.orders_xls(files)
    assert classify.classify(xls, xls.name)["format"] == "xls"
    assert formats.get("xls").read(xls, {})[0].header == ["order_id", "customer_id", "amount"]
    ods = samples.regions_ods(files)
    assert classify.classify(ods, ods.name)["format"] == "ods"
    sheet = formats.get("ods").read(ods, {})[0]
    assert sheet.header == ["region", "manager", "target"] and sheet.total_rows == 4


def test_pdf_properties_text_and_insight(files):
    path = samples.invoice_pdf(files)
    found = classify.classify(path, path.name)
    assert (found["format"], found["kind"]) == ("pdf", "unstructured")
    out = formats.get("pdf").extract(path, {})
    assert out["status"] == "complete" and not out["needs_ocr"]
    props = out["properties"]
    assert (props["page_count"], props["title"], props["author"]) == (2, "Invoice INV-2001", "Finance Team")
    assert props["created"].startswith("2026-03-12")
    assert "Acme Corp" in out["pages"][0]["text"]
    insight = out["insight"]
    assert insight["language"] == "en"
    assert "INV-2001" in insight["entities"]["code"]
    assert "acme@example.com" in insight["entities"]["email"]
    assert any("Acme Corp" in n for n in insight["entities"]["name"])
    assert insight["summary"]


def test_scanned_pdf_is_flagged_as_needing_ocr(files):
    out = formats.get("pdf").extract(samples.scanned_pdf(files), {})
    assert out["needs_ocr"] is True
    assert out["scanned_pages"] == [1]
    assert out["status"] == "partial"


def test_content_decides_not_the_extension(files):
    fake = files / "report.csv"
    fake.write_bytes(samples.invoice_pdf(files).read_bytes())
    found = classify.classify(fake, fake.name)
    assert found["format"] == "pdf"
    assert any("extension" in r for r in found["reasons"])


def test_executables_and_unknown_binaries_are_refused(files):
    exe = files / "setup.csv"
    exe.write_bytes(b"MZ\x90\x00" + b"\x00" * 200)
    with pytest.raises(BadRequest):
        classify.classify(exe, exe.name)
    blob = files / "blob.bin"
    blob.write_bytes(bytes(range(256)) * 20)
    with pytest.raises(BadRequest):
        classify.classify(blob, blob.name)


def test_zip_bombs_and_odd_member_names_are_refused(files):
    import zipfile

    bomb = files / "bomb.xlsx"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", "0" * (300 * 1024 * 1024))
    with pytest.raises(BadRequest):
        formats.get("xlsx").read(bomb, {})
    sneaky = files / "sneaky.xlsx"
    with zipfile.ZipFile(sneaky, "w") as archive:
        archive.writestr("../../etc/passwd", "x")
        archive.writestr("xl/workbook.xml", "<x/>")
    with pytest.raises(BadRequest):
        formats.get("xlsx").read(sneaky, {})


def test_handlers_are_pluggable_and_listed():
    names = [h.name for h in formats.handlers()]
    for expected in ("delimited", "xlsx", "xls", "ods", "pdf", "parquet", "jsonl", "json"):
        assert expected in names
    assert ".csv" in formats.supported_extensions() and ".pdf" in formats.supported_extensions()


def test_header_detection_and_date_formats():
    rows = [["Report"], [], ["id", "when", "amount"], ["1", "03/04/2026", "£1,200.50"], ["2", "15/04/2026", "£99"]]
    index, confidence = infer.detect_header(rows)
    assert index == 2 and confidence > 0.5
    when = infer.infer_column(["03/04/2026", "15/04/2026", "28/02/2026"])
    assert when["type"] == "DATE" and when["format"] == "%d/%m/%Y"
    money = infer.infer_column(["£1,200.50", "£99", "£3.10"])
    assert money["type"].startswith("DECIMAL") and money["format"] == "currency"


def test_samples_folder_is_not_needed(tmp_path: Path):
    assert samples.customers_csv(tmp_path).is_file()
