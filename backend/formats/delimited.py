"""CSV, TSV and other delimited text (semicolon, pipe)."""

import csv
import io
from pathlib import Path

import pyarrow as pa
import pyarrow.csv as pacsv

from backend import infer, interpret
from backend.errors import BadRequest
from backend.formats import STRUCTURED, Handler, Sheet, describe_plan
from backend.formats.textutil import control_ratio, decode_head
from backend.settings import max_columns, max_rows_per_table

DELIMITERS = [",", "\t", ";", "|"]


def sniff_delimiter(text: str) -> tuple[str, float]:
    """The delimiter whose count per line is most consistent over the first lines, and how consistent it is."""
    lines = [line for line in text.splitlines()[:50] if line.strip()]
    if len(lines) > 1 and not text.endswith(("\n", "\r")):
        lines = lines[:-1]  # the head may cut the last line short
    best, score = ",", 0.0
    for delimiter in DELIMITERS:
        counts = [len(next(csv.reader([line], delimiter=delimiter), [])) - 1 for line in lines]
        if not counts or max(counts) == 0:
            continue
        common = max(set(counts), key=counts.count)
        if common == 0:
            continue
        consistency = counts.count(common) / len(counts)
        value = consistency * min(1.0, 0.6 + 0.1 * common)
        if value > score:
            best, score = delimiter, value
    return best, round(score, 3)


class Delimited(Handler):
    name = "delimited"
    label = "Delimited text (CSV, TSV)"
    kind = STRUCTURED
    extensions = (".csv", ".tsv", ".tab", ".psv", ".txt")
    content_type = "text/csv"

    def sniff(self, head: bytes, extension: str) -> float:
        decoded = decode_head(head)
        if decoded is None or control_ratio(decoded[0]) > 0.01:
            return 0.0
        _, consistency = sniff_delimiter(decoded[0])
        if extension in (".csv", ".tsv", ".tab", ".psv"):
            return max(0.6, consistency)
        if extension == ".txt":
            return consistency * 0.75
        return consistency * 0.5

    def read(self, path: Path, options: dict) -> list[Sheet]:
        with open(path, "rb") as handle:
            head = handle.read(256 * 1024)
        decoded = decode_head(head)
        if decoded is None:
            raise BadRequest("The file does not look like text, so it cannot be read as CSV.")
        text, encoding = decoded
        delimiter = options.get("delimiter") or sniff_delimiter(text)[0]
        if delimiter not in DELIMITERS:
            raise BadRequest("The delimiter must be a comma, tab, semicolon or pipe.")
        skipped = []

        def on_invalid(row):
            skipped.append(row.number)
            return "skip"

        name = Path(options.get("filename") or path.name).stem
        rows, line_ends = _head_rows(text, delimiter)
        found = interpret.plan(name, rows, options.get("filename") or path.name, options)
        table_start, header_row = found["table_start"], found["header_row"]
        skip_lines = line_ends[table_start - 1] if 0 < table_start <= len(line_ends) else 0
        blanks = sum(1 for row in rows[table_start:max(header_row, table_start)] if not row)
        header_rel = header_row - table_start - blanks if header_row >= 0 else -1
        try:
            table = pacsv.read_csv(
                path,
                read_options=pacsv.ReadOptions(encoding="utf8" if encoding.startswith("utf-8") else encoding, autogenerate_column_names=True, block_size=8 << 20,
                                               skip_rows=skip_lines),
                parse_options=pacsv.ParseOptions(delimiter=delimiter, newlines_in_values=True, invalid_row_handler=on_invalid),
                convert_options=pacsv.ConvertOptions(column_types={}, strings_can_be_null=False, auto_dict_encode=False, quoted_strings_can_be_null=False,
                                                     include_missing_columns=True),
            )
        except pa.ArrowInvalid as exc:
            raise BadRequest(f"The file could not be read as delimited text: {str(exc).splitlines()[0][:200]}") from exc
        table = table.cast(pa.schema([(name_, pa.string()) for name_ in table.column_names]))
        if table.num_columns > max_columns():
            raise BadRequest(f"The file has {table.num_columns} columns; at most {max_columns()} are allowed (IMPORTFLOW_MAX_COLUMNS).")
        table = table.rename_columns([f"c{i}" for i in range(table.num_columns)])
        header = [str(v) if v is not None else "" for v in table.slice(header_rel, 1).to_pylist()[0].values()] if 0 <= header_rel < table.num_rows else []
        body = table.slice(header_rel + 1) if header_rel >= 0 else table
        limit = max_rows_per_table()
        truncated = body.num_rows > limit
        notes = [f"Read as {encoding} text separated by {'tab' if delimiter == chr(9) else repr(delimiter)}."]
        notes += describe_plan(found)
        if skipped:
            notes.append(f"{len(skipped)} rows had the wrong number of fields and were skipped (first at line {skipped[0]}).")
        if truncated:
            notes.append(f"Only the first {limit} rows were kept (IMPORTFLOW_MAX_ROWS).")
            body = body.slice(0, limit)
        return [Sheet(name=name, table=body, header=header, header_row=header_row, header_confidence=found["confidence"],
                      total_rows=body.num_rows, truncated=truncated, notes=notes, plan=found, table_start=table_start)]


def _head_rows(text: str, delimiter: str, count: int = 60) -> tuple[list[list[str]], list[int]]:
    """The first rows as the csv module reads them (empty lines as []), and the physical line each ends on."""
    rows, ends = [], []
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        for row in reader:
            rows.append(row)
            ends.append(reader.line_num)
            if len(rows) >= count:
                break
    except csv.Error:
        pass
    return rows, ends


def to_rows(text: str, delimiter: str = ",") -> list[list[str]]:
    return list(csv.reader(io.StringIO(text), delimiter=delimiter))
