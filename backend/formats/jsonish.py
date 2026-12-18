"""JSON arrays of objects and JSON Lines. Nested objects are flattened one level into dotted names."""

import json
from pathlib import Path

from backend.errors import BadRequest
from backend.formats import STRUCTURED, Handler, Sheet
from backend.formats.textutil import decode_head, string_table
from backend.settings import max_columns, max_rows_per_table

MAX_JSON_BYTES = 512 * 1024 * 1024


def _flatten(record) -> dict:
    if not isinstance(record, dict):
        return {"value": record}
    out = {}
    for key, value in record.items():
        if isinstance(value, dict):
            for inner, item in value.items():
                out[f"{key}.{inner}"] = json.dumps(item) if isinstance(item, (dict, list)) else item
        else:
            out[str(key)] = json.dumps(value) if isinstance(value, list) else value
    return out


def _sheet(records: list, name: str, notes: list[str]) -> Sheet:
    flat = [_flatten(item) for item in records]
    keys = list(dict.fromkeys(key for item in flat for key in item))
    if not keys:
        raise BadRequest("The JSON holds no fields to load.")
    if len(keys) > max_columns():
        raise BadRequest(f"The JSON has {len(keys)} distinct fields; at most {max_columns()} are allowed.")
    rows = [[None if item.get(key) is None else (str(item[key]).lower() if isinstance(item[key], bool) else item[key]) for key in keys] for item in flat]
    return Sheet(name=name, table=string_table(rows, len(keys)), header=keys, header_row=0, header_confidence=1.0,
                 total_rows=len(rows), notes=notes)


class JsonLines(Handler):
    name = "jsonl"
    label = "JSON Lines (.jsonl)"
    kind = STRUCTURED
    extensions = (".jsonl", ".ndjson")
    content_type = "application/x-ndjson"

    def sniff(self, head: bytes, extension: str) -> float:
        decoded = decode_head(head)
        if decoded is None:
            return 0.0
        lines = [line.strip() for line in decoded[0].splitlines()[:20] if line.strip()][:-1] or decoded[0].splitlines()[:1]
        good = 0
        for line in lines:
            try:
                good += isinstance(json.loads(line), dict)
            except ValueError:
                pass
        if not lines or good < len(lines):
            return 0.0
        return 0.95 if extension in self.extensions else 0.7 if len(lines) > 1 else 0.3

    def read(self, path: Path, options: dict) -> list[Sheet]:
        records, limit = [], max_rows_per_table()
        with open(path, encoding="utf-8-sig", errors="replace") as handle:
            for number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    records.append(json.loads(line))
                except ValueError as exc:
                    raise BadRequest(f"Line {number} is not valid JSON: {exc.msg}.") from exc
                if len(records) >= limit:
                    break
        return [_sheet(records, Path(options.get("filename") or path.name).stem, [])]


class JsonDocument(Handler):
    name = "json"
    label = "JSON (.json)"
    kind = STRUCTURED
    extensions = (".json",)
    content_type = "application/json"

    def sniff(self, head: bytes, extension: str) -> float:
        decoded = decode_head(head)
        if decoded is None:
            return 0.0
        text = decoded[0].lstrip()
        if text.startswith("[") or (text.startswith("{") and extension == ".json"):
            return 0.9 if extension == ".json" else 0.4
        return 0.0

    def read(self, path: Path, options: dict) -> list[Sheet]:
        if path.stat().st_size > MAX_JSON_BYTES:
            raise BadRequest("JSON files over 512 MB must be uploaded as JSON Lines (.jsonl), one object per line.")
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        except ValueError as exc:
            raise BadRequest(f"The file is not valid JSON: {exc}") from exc
        notes = []
        if isinstance(data, dict):
            lists = [(key, value) for key, value in data.items() if isinstance(value, list) and value and isinstance(value[0], dict)]
            if not lists:
                data = [data]
            else:
                key, data = max(lists, key=lambda item: len(item[1]))
                notes.append(f"Loaded the array under {key!r}.")
        if not isinstance(data, list) or not data:
            raise BadRequest("The JSON must be an array of objects, or an object holding one.")
        return [_sheet(data[: max_rows_per_table()], Path(options.get("filename") or path.name).stem, notes)]
