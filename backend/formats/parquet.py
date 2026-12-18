"""Apache Parquet files. Columns keep the types stored in the file."""

from pathlib import Path

import pyarrow.parquet as pq

from backend.errors import BadRequest
from backend.formats import STRUCTURED, Handler, Sheet
from backend.settings import max_columns, max_rows_per_table


class Parquet(Handler):
    name = "parquet"
    label = "Apache Parquet"
    kind = STRUCTURED
    extensions = (".parquet", ".parq")
    content_type = "application/vnd.apache.parquet"

    def sniff(self, head: bytes, extension: str) -> float:
        return 0.98 if head.startswith(b"PAR1") else 0.0

    def read(self, path: Path, options: dict) -> list[Sheet]:
        try:
            parquet = pq.ParquetFile(path)
        except Exception as exc:
            raise BadRequest(f"The Parquet file could not be read: {str(exc)[:200]}") from exc
        if len(parquet.schema_arrow) > max_columns():
            raise BadRequest(f"The file has {len(parquet.schema_arrow)} columns; at most {max_columns()} are allowed.")
        table = parquet.read()
        truncated = table.num_rows > max_rows_per_table()
        table = table.slice(0, max_rows_per_table())
        names = list(table.column_names)
        table = table.rename_columns([f"c{i}" for i in range(len(names))])
        return [Sheet(name=Path(options.get("filename") or path.name).stem, table=table, header=names, header_row=0, typed=True,
                      total_rows=table.num_rows, truncated=truncated)]
