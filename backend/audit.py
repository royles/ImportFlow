"""An append-only log of what happened: uploads, commits, decisions, connection changes and queries.

Entries never hold data values or secrets, only names, ids, counts and outcomes.
"""

import csv
import io

from backend import db, security


def record(action: str, dataset_id: str = "", **detail) -> None:
    principal = security.current()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO audit (at, username, surface, action, dataset_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
            (db.now(), principal.username if principal else "", principal.surface if principal else "system", action, dataset_id, db.dumps(detail)),
        )


def list_entries(action: str = "", dataset_id: str = "", limit: int = 100, offset: int = 0) -> dict:
    where, params = ["1 = 1"], []
    if action:
        where.append("action = ?")
        params.append(action)
    if dataset_id:
        where.append("dataset_id = ?")
        params.append(dataset_id)
    limit = max(1, min(int(limit or 100), 1000))
    with db.connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM audit WHERE {' AND '.join(where)}", tuple(params)).fetchone()[0]
        items = db.rows(conn, f"SELECT * FROM audit WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ? OFFSET ?", (*params, limit, max(0, int(offset or 0))))
    for item in items:
        item["detail"] = db.loads(item["detail"], {})
    return {"entries": items, "total": total}


def _cell(value):
    text = "" if value is None else str(value)
    # Cells a spreadsheet would run as a formula, including after leading whitespace (OWASP CSV injection).
    return "'" + text if text.lstrip()[:1] in ("=", "+", "-", "@") or text[:1] in ("\t", "\r") else text


def export_csv() -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["id", "at", "username", "surface", "action", "dataset_id", "detail"])
    with db.connect() as conn:
        for item in conn.execute("SELECT * FROM audit ORDER BY id"):
            writer.writerow([_cell(item[key]) for key in ("id", "at", "username", "surface", "action", "dataset_id", "detail")])
    return out.getvalue()
