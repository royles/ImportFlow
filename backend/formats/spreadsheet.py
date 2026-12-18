"""Spreadsheets: Excel (.xlsx, .xlsm, .xls) and OpenDocument (.ods). Each non-empty sheet becomes a table."""

import zipfile
from pathlib import Path
from xml.etree import ElementTree

from backend import interpret
from backend.errors import BadRequest
from backend.formats import STRUCTURED, Handler, Sheet, describe_plan
from backend.formats.textutil import cell_text, string_table
from backend.settings import max_columns, max_rows_per_table

MAX_EXPANSION = 100  # largest allowed ratio of unpacked to packed size, against zip bombs
MAX_UNPACKED = 4 * 1024 ** 3


def check_zip(path: Path) -> zipfile.ZipFile:
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise BadRequest("The file is not a valid spreadsheet (its zip container is damaged).") from exc
    infos = archive.infolist()
    unpacked = sum(info.file_size for info in infos)
    packed = max(1, path.stat().st_size)
    if len(infos) > 10_000 or unpacked > MAX_UNPACKED or unpacked / packed > MAX_EXPANSION:
        archive.close()
        raise BadRequest("The spreadsheet unpacks to far more data than its size suggests, so it was refused.")
    for info in infos:
        if info.filename.startswith("/") or ".." in info.filename.split("/"):
            archive.close()
            raise BadRequest("The spreadsheet contains unsafe paths, so it was refused.")
    return archive


def _zip_names(head: bytes) -> bytes:
    return head[:65536]


def _build(name: str, rows: list[list], options: dict, notes: list[str] | None = None) -> Sheet | None:
    rows = [row for row in rows]
    while rows and all(cell is None for cell in rows[-1]):
        rows.pop()
    if not rows:
        return None
    width = max(len(row) for row in rows)
    while width and all(len(row) < width or row[width - 1] is None for row in rows):
        width -= 1
    if width == 0:
        return None
    if width > max_columns():
        raise BadRequest(f"Sheet {name!r} has {width} columns; at most {max_columns()} are allowed.")
    found = interpret.plan(name, [[cell_text(c) for c in row] for row in rows[:60]], options.get("filename") or "", options)
    header_row, table_start = found["header_row"], found["table_start"]
    header = [cell_text(c) or "" for c in rows[header_row]] if header_row >= 0 else []
    body = rows[header_row + 1:] if header_row >= 0 else rows[table_start:]
    limit = max_rows_per_table()
    truncated = len(body) > limit
    body = body[:limit]
    return Sheet(name=name, table=string_table(body, width), header=header, header_row=header_row, header_confidence=found["confidence"],
                 total_rows=len(body), truncated=truncated, plan=found, table_start=table_start,
                 notes=list(notes or []) + describe_plan(found) + ([f"Only the first {limit} rows were kept."] if truncated else []))


def _wanted(name: str, options: dict) -> bool:
    chosen = options.get("sheets")
    return not chosen or name in chosen


class Xlsx(Handler):
    name = "xlsx"
    label = "Excel workbook (.xlsx)"
    kind = STRUCTURED
    extensions = (".xlsx", ".xlsm")
    content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    def sniff(self, head: bytes, extension: str) -> float:
        if not head.startswith(b"PK\x03\x04"):
            return 0.0
        if b"xl/" in _zip_names(head):
            return 0.97
        return 0.6 if extension in self.extensions else 0.0

    def read(self, path: Path, options: dict) -> list[Sheet]:
        import openpyxl

        check_zip(path).close()
        handle = open(path, "rb")  # a file object, since openpyxl refuses names without an Excel extension
        try:
            book = openpyxl.load_workbook(handle, read_only=True, data_only=True)
        except Exception as exc:
            handle.close()
            raise BadRequest(f"The workbook could not be opened: {str(exc)[:200]}") from exc
        sheets = []
        limit = max_rows_per_table() + 100
        try:
            for ws in book.worksheets:
                if not _wanted(ws.title, options):
                    continue
                rows = []
                for row in ws.iter_rows(values_only=True):
                    rows.append([cell_text(c) for c in row[: max_columns() + 1]])
                    if len(rows) > limit:
                        break
                sheet = _build(ws.title, rows, options)
                if sheet:
                    sheets.append(sheet)
        finally:
            book.close()
            handle.close()
        return sheets


class Xls(Handler):
    name = "xls"
    label = "Excel 97-2003 workbook (.xls)"
    kind = STRUCTURED
    extensions = (".xls",)
    content_type = "application/vnd.ms-excel"

    def sniff(self, head: bytes, extension: str) -> float:
        if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            return 0.9 if extension == ".xls" else 0.5
        return 0.0

    def read(self, path: Path, options: dict) -> list[Sheet]:
        try:
            import xlrd
        except ImportError as exc:
            raise BadRequest("Reading .xls needs the xlrd package. Install the requirements, or save the file as .xlsx.") from exc
        try:
            book = xlrd.open_workbook(str(path), on_demand=True)
        except Exception as exc:
            raise BadRequest(f"The .xls workbook could not be opened: {str(exc)[:200]}") from exc
        sheets = []
        try:
            for index in range(book.nsheets):
                ws = book.sheet_by_index(index)
                if not _wanted(ws.name, options):
                    continue
                rows = []
                for r in range(min(ws.nrows, max_rows_per_table() + 100)):
                    out = []
                    for c in range(min(ws.ncols, max_columns() + 1)):
                        cell = ws.cell(r, c)
                        if cell.ctype == xlrd.XL_CELL_DATE:
                            out.append(cell_text(xlrd.xldate_as_datetime(cell.value, book.datemode)))
                        elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                            out.append(cell_text(bool(cell.value)))
                        elif cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
                            out.append(None)
                        else:
                            out.append(cell_text(cell.value))
                    rows.append(out)
                sheet = _build(ws.name, rows, options)
                if sheet:
                    sheets.append(sheet)
                book.unload_sheet(index)
        finally:
            book.release_resources()
        return sheets


_T = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
_O = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
_TX = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
MAX_REPEAT = 1000  # repeated empty cells and rows at the edge of a sheet are not expanded beyond this


class Ods(Handler):
    name = "ods"
    label = "OpenDocument spreadsheet (.ods)"
    kind = STRUCTURED
    extensions = (".ods",)
    content_type = "application/vnd.oasis.opendocument.spreadsheet"

    def sniff(self, head: bytes, extension: str) -> float:
        if head.startswith(b"PK\x03\x04") and b"application/vnd.oasis.opendocument.spreadsheet" in head[:200]:
            return 0.97
        return 0.0

    def read(self, path: Path, options: dict) -> list[Sheet]:
        archive = check_zip(path)
        try:
            with archive.open("content.xml") as handle:
                return self._parse(handle, options)
        except KeyError as exc:
            raise BadRequest("The .ods file has no content.xml.") from exc
        except ElementTree.ParseError as exc:
            raise BadRequest(f"The .ods file could not be parsed: {exc}") from exc
        finally:
            archive.close()

    def _parse(self, handle, options: dict) -> list[Sheet]:
        sheets, rows, row, name = [], [], [], ""
        limit = max_rows_per_table() + 100
        for event, element in ElementTree.iterparse(handle, events=("start", "end")):
            tag = element.tag
            if event == "start" and tag == f"{_T}table":
                name, rows = element.get(f"{_T}name") or f"Sheet{len(sheets) + 1}", []
            elif event == "start" and tag == f"{_T}table-row":
                row = []
            elif event == "end" and tag in (f"{_T}table-cell", f"{_T}covered-table-cell"):
                value = self._cell(element)
                repeat = min(int(element.get(f"{_T}number-columns-repeated") or 1), MAX_REPEAT if value is None else max_columns())
                row.extend([value] * repeat)
                element.clear()
            elif event == "end" and tag == f"{_T}table-row":
                while row and row[-1] is None:
                    row.pop()
                repeat = int(element.get(f"{_T}number-rows-repeated") or 1)
                repeat = min(repeat, 1 if not row else MAX_REPEAT)
                if len(rows) < limit:
                    rows.extend([list(row[: max_columns() + 1]) for _ in range(repeat)])
                element.clear()
            elif event == "end" and tag == f"{_T}table":
                if _wanted(name, options):
                    sheet = _build(name, rows, options)
                    if sheet:
                        sheets.append(sheet)
                element.clear()
        return sheets

    @staticmethod
    def _cell(element) -> str | None:
        kind = element.get(f"{_O}value-type")
        if kind in ("float", "percentage", "currency"):
            return cell_text(float(element.get(f"{_O}value")))
        if kind == "date":
            return element.get(f"{_O}date-value", "")[:19].replace("T", " ") or None
        if kind == "boolean":
            return "true" if element.get(f"{_O}boolean-value") == "true" else "false"
        text = "\n".join("".join(p.itertext()) for p in element.iter(f"{_TX}p"))
        return text if text.strip() else None
