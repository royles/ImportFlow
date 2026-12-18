"""Sample files for the tests, made on the fly so no binary files live in the repository.

The set tells one story so linkage can be tested across formats: a customer list (CSV),
an orders workbook whose orders refer to those customers (spreadsheet), and an invoice
(PDF) that names one of the customers and quotes their customer id.
"""

import zipfile
import zlib
from pathlib import Path

CUSTOMERS = [
    ("C-1001", "Acme Corp", "London", "acme@example.com"),
    ("C-1002", "Globex Ltd", "Leeds", "info@globex.example"),
    ("C-1003", "Initech", "Bristol", "hello@initech.example"),
    ("C-1004", "Umbrella Group", "York", "contact@umbrella.example"),
    ("C-1005", "Stark Industries", "Bath", "sales@stark.example"),
    ("C-1006", "Wayne Enterprises", "Derby", "office@wayne.example"),
    ("C-1007", "Hooli", "Oxford", "team@hooli.example"),
    ("C-1008", "Vandelay Imports", "Cambridge", "art@vandelay.example"),
]

ORDERS = [
    (f"O-{5000 + i}", CUSTOMERS[i % len(CUSTOMERS)][0], f"2026-0{1 + i % 9}-{10 + i % 18:02d}", round(100 + i * 37.5, 2), ["Widget", "Gadget", "Gizmo"][i % 3])
    for i in range(24)
]


def customers_csv(folder: Path, name: str = "customers.csv", rows=CUSTOMERS) -> Path:
    path = folder / name
    lines = ["customer_id,name,city,email"] + [",".join(r) for r in rows]
    path.write_text("\n".join(lines) + "\n")
    return path


def orders_xlsx(folder: Path, name: str = "orders.xlsx") -> Path:
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "Orders"
    sheet.append(["Quarterly orders export"])  # a title row above the header
    sheet.append([])
    sheet.append(["order_id", "customer_id", "order_date", "amount", "product"])
    import datetime as dt

    for order_id, customer, date, amount, product in ORDERS:
        sheet.append([order_id, customer, dt.date.fromisoformat(date), amount, product])
    products = book.create_sheet("Products")
    products.append(["product", "unit_price", "in_stock"])
    for row in (("Widget", 9.5, True), ("Gadget", 24.0, False), ("Gizmo", 3.25, True)):
        products.append(list(row))
    path = folder / name
    book.save(path)
    return path


def orders_xls(folder: Path, name: str = "orders.xls") -> Path:
    import xlwt

    book = xlwt.Workbook()
    sheet = book.add_sheet("Orders")
    for col, title in enumerate(["order_id", "customer_id", "amount"]):
        sheet.write(0, col, title)
    for row, (order_id, customer, _date, amount, _product) in enumerate(ORDERS[:10], start=1):
        sheet.write(row, 0, order_id)
        sheet.write(row, 1, customer)
        sheet.write(row, 2, amount)
    path = folder / name
    book.save(str(path))
    return path


def regions_ods(folder: Path, name: str = "regions.ods") -> Path:
    rows = [["region", "manager", "target"], ["North", "Ann", "1200"], ["South", "Bob", "900"], ["East", "Cy", "1500"], ["West", "Di", "1100"]]

    def cell(value: str) -> str:
        if value.isdigit():
            return f'<table:table-cell office:value-type="float" office:value="{value}"><text:p>{value}</text:p></table:table-cell>'
        return f'<table:table-cell office:value-type="string"><text:p>{value}</text:p></table:table-cell>'

    body = "".join("<table:table-row>" + "".join(cell(v) for v in r) + "</table:table-row>" for r in rows)
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        f'<office:body><office:spreadsheet><table:table table:name="Regions">{body}</table:table></office:spreadsheet></office:body>'
        "</office:document-content>"
    )
    path = folder / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(zipfile.ZipInfo("mimetype"), "application/vnd.oasis.opendocument.spreadsheet")
        archive.writestr("content.xml", content)
        archive.writestr("META-INF/manifest.xml", '<?xml version="1.0"?><manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0"/>')
    return path


def _pdf(objects: list[bytes]) -> bytes:
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info 2 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def text_pdf(folder: Path, pages: list[list[str]], name: str = "document.pdf", title: str = "", author: str = "") -> Path:
    """A real PDF with one Helvetica text stream per page, and Info metadata."""
    count = len(pages)
    # 1 catalog, 2 info, 3 pages, 4 font, then per page: page object and content stream
    kids = " ".join(f"{5 + 2 * i} 0 R" for i in range(count))
    objects = [
        b"<< /Type /Catalog /Pages 3 0 R >>",
        f"<< /Title ({_escape(title)}) /Author ({_escape(author)}) /CreationDate (D:20260312094500Z) >>".encode(),
        f"<< /Type /Pages /Kids [{kids}] /Count {count} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, lines in enumerate(pages):
        ops = ["BT", "/F1 11 Tf", "14 TL", "50 780 Td"]
        for line in lines:
            ops.append(f"({_escape(line)}) Tj T*")
        ops.append("ET")
        stream = "\n".join(ops).encode()
        objects.append(f"<< /Type /Page /Parent 3 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents {6 + 2 * i} 0 R >>".encode())
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    path = folder / name
    path.write_bytes(_pdf(objects))
    return path


def scanned_pdf(folder: Path, name: str = "scan.pdf") -> Path:
    """A PDF whose only page is an image: no text layer, as a scanner makes."""
    width = height = 64
    pixels = zlib.compress(bytes((x * 4) % 256 for _ in range(height) for x in range(width)))
    objects = [
        b"<< /Type /Catalog /Pages 3 0 R >>",
        b"<< /Title (Scanned letter) /Producer (Scanner) >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 3 0 R /MediaBox [0 0 595 842] /Resources << /XObject << /Im1 5 0 R >> >> /Contents 6 0 R >>",
        f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} /ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode /Length {len(pixels)} >>\nstream\n".encode()
        + pixels + b"\nendstream",
    ]
    draw = b"q 500 0 0 700 50 70 cm /Im1 Do Q"
    objects.append(f"<< /Length {len(draw)} >>\nstream\n".encode() + draw + b"\nendstream")
    path = folder / name
    path.write_bytes(_pdf(objects))
    return path


def invoice_pdf(folder: Path, name: str = "invoice.pdf") -> Path:
    return text_pdf(folder, [
        ["INVOICE INV-2001", "Billed to: Acme Corp (customer C-1001)", "Address: 1 High Street, London",
         "Contact: acme@example.com", "Order O-5000 for Widget, total $100.00, due 2026-04-15.",
         "Thank you for your business. Payment terms are thirty days from the invoice date."],
        ["Page two lists the delivery notes.", "Delivered by Globex Ltd courier on 2026-03-20 to Acme Corp.",
         "Questions about this invoice go to accounts@example.com."],
    ], name=name, title="Invoice INV-2001", author="Finance Team")
