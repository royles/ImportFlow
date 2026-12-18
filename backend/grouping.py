"""Collections (groups of related datasets) and merge actions with lineage and undo.

Collections are proposed from the link graph: datasets connected by links that are not
rejected and at least IMPORTFLOW_LINK_REVIEW_BELOW confident form a group. A person accepts
(active), renames, edits or dismisses a proposal; dismissed groups are not proposed again.

Actions combine datasets and are only ever applied on request (or by a guidance answer,
a learned rule, or the opt-in auto-apply threshold):

- append: the source's rows are appended to the target's table, as a new target version.
- new_version: the target's table is replaced by the source's rows, as a new target version.
- unified_view: a new read-only dataset that stacks both tables by column name.

Every applied action records what it changed, and `undo` puts it back: the target's Iceberg
tables are restored to the snapshot before the action and the version is removed, or the
view is deleted. The source dataset is never changed or removed.
"""

import re
from collections import Counter

from backend import access, audit, catalog, connections, db, security
from backend.errors import BadRequest, NotFound
from backend.settings import link_review_below
from backend.storage import iceberg

ACTIONS = ("append", "new_version", "unified_view")


# --- collections ----------------------------------------------------------------------------

def _components() -> list[tuple[set[str], list[dict]]]:
    with db.connect() as conn:
        links = db.rows(conn, "SELECT * FROM relationships WHERE status != 'rejected' AND confidence >= ?", (link_review_below(),))
    parent: dict[str, str] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for link in links:
        parent[find(link["a_dataset"])] = find(link["b_dataset"])
    groups: dict[str, set[str]] = {}
    for node in list(parent):
        groups.setdefault(find(node), set()).add(node)
    return [(members, [l for l in links if l["a_dataset"] in members]) for members in groups.values() if len(members) >= 2]


def _name_for(members: set[str]) -> str:
    with db.connect() as conn:
        names = [r["name"] for r in db.rows(conn, f"SELECT name FROM datasets WHERE id IN ({','.join('?' * len(members))})", tuple(members))]
    words = Counter(w for n in names for w in set(re.findall(r"[A-Za-z]{3,}", n.lower())))
    common = [w for w, c in words.most_common(3) if c >= 2]
    return (" ".join(common).title() if common else names[0] if names else "Related data") + " collection"


def refresh() -> None:
    """Propose collections for groups of linked datasets that no collection covers yet."""
    with db.connect() as conn:
        existing = []
        for coll in db.rows(conn, "SELECT id, status FROM collections"):
            members = {r["dataset_id"] for r in db.rows(conn, "SELECT dataset_id FROM collection_members WHERE collection_id = ?", (coll["id"],))}
            existing.append((coll, members))
    for members, links in _components():
        covering = [(c, m) for c, m in existing if m & members]
        if any(m >= members for _, m in covering):
            continue
        proposed = next((c for c, m in covering if c["status"] == "proposed"), None)
        confidence = round(sum(l["confidence"] for l in links) / max(1, len(links)), 3)
        evidence = {"links": [l["id"] for l in links][:50], "kinds": dict(Counter(l["kind"] for l in links))}
        with db.connect() as conn:
            if proposed:
                for member in members:
                    conn.execute("INSERT OR IGNORE INTO collection_members (collection_id, dataset_id) VALUES (?, ?)", (proposed["id"], member))
                conn.execute("UPDATE collections SET confidence = ?, evidence = ?, updated_at = ? WHERE id = ?",
                             (confidence, db.dumps(evidence), db.now(), proposed["id"]))
            elif not covering:
                cid = db.new_id("c")
                conn.execute("INSERT INTO collections (id, name, confidence, evidence, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                             (cid, _name_for(members), confidence, db.dumps(evidence), db.now(), db.now()))
                for member in members:
                    conn.execute("INSERT INTO collection_members (collection_id, dataset_id) VALUES (?, ?)", (cid, member))


def _collection_public(conn, coll: dict, visible: set[str]) -> dict | None:
    members = [r["dataset_id"] for r in db.rows(conn, "SELECT dataset_id FROM collection_members WHERE collection_id = ?", (coll["id"],))]
    shown = [m for m in members if m in visible]
    if len(shown) < 1 or (coll["status"] == "proposed" and len(shown) < len(members)):
        return None
    names = {r["id"]: r for r in db.rows(conn, f"SELECT id, name, kind FROM datasets WHERE id IN ({','.join('?' * len(shown))})", tuple(shown))}
    return {"id": coll["id"], "name": coll["name"], "description": coll["description"], "status": coll["status"], "confidence": coll["confidence"],
            "evidence": db.loads(coll["evidence"], {}), "members": [{"id": m, "name": names[m]["name"], "kind": names[m]["kind"]} for m in shown if m in names],
            "hidden_members": len(members) - len(shown), "created_at": coll["created_at"], "updated_at": coll["updated_at"]}


def list_collections(include_dismissed: bool = False) -> list[dict]:
    with db.connect() as conn:
        visible = access.visible_ids(conn)
        items = db.rows(conn, "SELECT * FROM collections" + ("" if include_dismissed else " WHERE status != 'dismissed'") + " ORDER BY updated_at DESC")
        return [c for c in (_collection_public(conn, i, visible) for i in items) if c]


def get_collection(cid: str) -> dict:
    with db.connect() as conn:
        item = db.row(conn, "SELECT * FROM collections WHERE id = ?", (cid,))
        found = _collection_public(conn, item, access.visible_ids(conn)) if item else None
    if not found:
        raise NotFound("There is no such collection.")
    found["actions"] = [a for a in list_actions() if set(a["datasets"]) & {m["id"] for m in found["members"]}]
    return found


def update_collection(cid: str, payload: dict) -> dict:
    current = get_collection(cid)
    with db.connect() as conn:
        for member in current["members"]:
            access.get_visible(conn, member["id"])
        fields = {}
        if "name" in payload:
            fields["name"] = str(payload["name"] or "").strip()[:120] or current["name"]
        if "description" in payload:
            fields["description"] = str(payload["description"] or "")[:2000]
        if "status" in payload:
            if payload["status"] not in ("proposed", "active", "dismissed"):
                raise BadRequest("status must be proposed, active or dismissed.")
            fields["status"] = payload["status"]
        if fields:
            fields["updated_at"] = db.now()
            conn.execute(f"UPDATE collections SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", (*fields.values(), cid))
        for member in payload.get("add") or []:
            conn.execute("INSERT OR IGNORE INTO collection_members (collection_id, dataset_id) VALUES (?, ?)", (cid, access.get_visible(conn, member)["id"]))
        for member in payload.get("remove") or []:
            conn.execute("DELETE FROM collection_members WHERE collection_id = ? AND dataset_id = ?", (cid, member))
    audit.record("collection.update", "", collection=cid, changed=sorted(k for k in payload))
    return get_collection(cid)


def create_collection(name: str, members: list[str], description: str = "") -> dict:
    with db.connect() as conn:
        ids = [access.get_visible(conn, m)["id"] for m in members]
        cid = db.new_id("c")
        conn.execute("INSERT INTO collections (id, name, description, status, confidence, created_at, updated_at) VALUES (?, ?, ?, 'active', 1, ?, ?)",
                     (cid, str(name or "Collection").strip()[:120], str(description or "")[:2000], db.now(), db.now()))
        for member in ids:
            conn.execute("INSERT OR IGNORE INTO collection_members (collection_id, dataset_id) VALUES (?, ?)", (cid, member))
    audit.record("collection.create", "", collection=cid, members=ids)
    return get_collection(cid)


# --- actions --------------------------------------------------------------------------------

def _action_public(item: dict, names: dict) -> dict:
    datasets = db.loads(item["datasets"], [])
    return {"id": item["id"], "kind": item["kind"], "datasets": datasets, "dataset_names": {d: names.get(d, "") for d in datasets},
            "payload": db.loads(item["payload"], {}), "status": item["status"], "confidence": item["confidence"], "evidence": db.loads(item["evidence"], {}),
            "created_at": item["created_at"], "applied_by": item["applied_by"], "applied_at": item["applied_at"], "undo": db.loads(item["undo"], {})}


def list_actions(status: str = "") -> list[dict]:
    with db.connect() as conn:
        visible = access.visible_ids(conn)
        names = {r["id"]: r["name"] for r in db.rows(conn, "SELECT id, name FROM datasets")}
        items = db.rows(conn, "SELECT * FROM actions" + (" WHERE status = ?" if status else "") + " ORDER BY created_at DESC LIMIT 500", (status,) if status else ())
    return [_action_public(i, names) for i in items if set(db.loads(i["datasets"], [])) <= visible]


def get_action(action_id: str) -> dict:
    found = next((a for a in list_actions() if a["id"] == action_id), None)
    if found is None:
        raise NotFound("There is no such action.")
    return found


def propose(kind: str, datasets: list[str], payload: dict, confidence: float = 0.0, evidence: dict | None = None) -> dict:
    if kind not in ACTIONS:
        raise BadRequest(f"Actions are: {', '.join(ACTIONS)}.")
    with db.connect() as conn:
        ids = [access.get_visible(conn, d)["id"] for d in datasets]
        if len(ids) < 2 or len(set(ids)) != len(ids):
            raise BadRequest("Choose two different datasets.")
        for d in ids:
            if db.row(conn, "SELECT kind, origin FROM datasets WHERE id = ?", (d,))["kind"] != "structured":
                raise BadRequest("Only tables can be combined.")
        action_id = db.new_id("a")
        payload = {**payload, "source": payload.get("source") or ids[0], "target": payload.get("target") or ids[1]}
        conn.execute("INSERT INTO actions (id, kind, datasets, payload, confidence, evidence, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (action_id, kind, db.dumps(ids), db.dumps(payload), confidence, db.dumps(evidence or {}), db.now()))
    audit.record("action.propose", ids[1], action_id=action_id, kind=kind, datasets=ids)
    return get_action(action_id)


def _pick_table(dataset_id: str, wanted: str = "") -> tuple[dict, dict, list[dict]]:
    with db.connect() as conn:
        dataset = db.row(conn, "SELECT * FROM datasets WHERE id = ?", (dataset_id,))
        version = db.row(conn, "SELECT * FROM versions WHERE dataset_id = ? AND number = ?", (dataset_id, dataset["current_version"]))
    if dataset["origin"] == "view" or version is None:
        raise BadRequest(f"{dataset['name']} is a view and cannot be changed or merged from directly.")
    tables = db.loads(version["tables"], [])
    entry = next((t for t in tables if t["name"] == wanted), tables[0] if tables else None)
    if entry is None:
        raise BadRequest(f"{dataset['name']} has no tables.")
    return dataset, entry, tables


def apply(action_id: str) -> dict:
    with db.connect() as conn:
        item = db.row(conn, "SELECT * FROM actions WHERE id = ?", (action_id,))
    if item is None:
        raise NotFound("There is no such action.")
    if item["status"] == "applied":
        raise BadRequest("This action was already applied.")
    payload = db.loads(item["payload"], {})
    with db.connect() as conn:
        access.get_visible(conn, payload["source"])
        if item["kind"] != "unified_view":
            access.get_editable(conn, payload["target"])
        else:
            access.get_visible(conn, payload["target"])
    if item["kind"] == "unified_view":
        undo = _unified_view(payload)
    else:
        undo = _merge_rows(item["kind"], payload, action_id)
    with db.connect() as conn:
        conn.execute("UPDATE actions SET status = 'applied', undo = ?, applied_by = ?, applied_at = ? WHERE id = ?",
                     (db.dumps(undo), security.new_owner(), db.now(), action_id))
    audit.record("action.apply", payload["target"], action_id=action_id, kind=item["kind"], source=payload["source"], undo=undo)
    from backend import jobs

    jobs.submit("link", undo.get("view_dataset") or payload["target"])
    return get_action(action_id)


def _merge_rows(kind: str, payload: dict, action_id: str) -> dict:
    source, source_entry, _ = _pick_table(payload["source"], payload.get("source_table", ""))
    target, target_entry, target_tables = _pick_table(payload["target"], payload.get("target_table", ""))
    data = catalog.read_table(source_entry)
    lakehouse = connections.record(target_entry["lakehouse_id"])
    cat = connections.catalog_for(lakehouse)
    before = iceberg.load(cat, target_entry["identifier"]).current_snapshot()
    written = iceberg.write(cat, *target_entry["identifier"].split(".", 1), data, "append" if kind == "append" else "replace")
    total = iceberg.read(cat, written["identifier"])
    tables = [{**t, **({**written, "rows": total.num_rows, "columns": [{"name": f.name, "type": str(f.type)} for f in total.schema]}
                       if t["name"] == target_entry["name"] else {})} for t in target_tables]
    from backend import engine

    with db.connect() as conn:
        number = (conn.execute("SELECT MAX(number) FROM versions WHERE dataset_id = ?", (target["id"],)).fetchone()[0] or 0) + 1
        conn.execute(
            "INSERT INTO versions (id, dataset_id, number, mode, created_by, created_at, filename, format, rows, tables, profile, lineage) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (db.new_id("v"), target["id"], number, "merge" if kind == "append" else "replace", security.new_owner(), db.now(), "", "iceberg",
             sum(t.get("rows", 0) for t in tables), db.dumps(tables), db.dumps({target_entry["name"]: engine.profile(total)}),
             db.dumps({"action": action_id, "kind": kind, "from_dataset": source["id"], "from_table": source_entry["name"],
                       "from_version": source["current_version"]})),
        )
        conn.execute("UPDATE datasets SET current_version = ?, updated_at = ? WHERE id = ?", (number, db.now(), target["id"]))
    return {"dataset": target["id"], "version": number, "previous_version": target["current_version"], "table": target_entry["identifier"],
            "lakehouse_id": lakehouse["id"], "snapshot_before": before.snapshot_id if before else None, "rows_added": data.num_rows}


def _unified_view(payload: dict) -> dict:
    from backend import query

    names, parts = [], []
    for dataset_id, wanted in ((payload["target"], payload.get("target_table", "")), (payload["source"], payload.get("source_table", ""))):
        dataset, entry, _ = _pick_table(dataset_id, wanted)
        names.append(dataset["name"])
        label = dataset["name"].replace("'", "''")
        parts.append(f"SELECT *, '{label}' AS _source FROM \"{entry['name']}\"")
    sql = " UNION ALL BY NAME ".join(parts)
    query.check_view(sql)
    from backend import ingest

    with db.connect() as conn:
        view_id = db.new_id("d")
        name = f"{names[0]} + {names[1]}"[:120]
        conn.execute(
            "INSERT INTO datasets (id, name, slug, description, kind, owner, visibility, origin, view_sql, current_version, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'structured', ?, 'private', 'view', ?, 0, ?, ?)",
            (view_id, name, ingest.slugify(name + " view", conn), f"Unified view of {names[0]} and {names[1]}, stacked by column name.",
             security.new_owner(), sql, db.now(), db.now()),
        )
    return {"view_dataset": view_id}


def undo(action_id: str) -> dict:
    action = get_action(action_id)
    if action["status"] != "applied":
        raise BadRequest("Only an applied action can be undone; this one was already undone or never applied.")
    record = action["undo"]
    with db.connect() as conn:
        if record.get("view_dataset"):
            conn.execute("DELETE FROM datasets WHERE id = ?", (record["view_dataset"],))
        else:
            target = access.get_editable(conn, record["dataset"])
            if target["current_version"] != record["version"]:
                raise BadRequest(f"{target['name']} changed after this action (it is now at version {target['current_version']}). "
                                 "Undo the later changes first, newest first.")
    if not record.get("view_dataset"):
        cat = connections.catalog_for(connections.record(record["lakehouse_id"]))
        iceberg.restore(cat, record["table"], record["snapshot_before"])
        with db.connect() as conn:
            conn.execute("DELETE FROM versions WHERE dataset_id = ? AND number = ?", (record["dataset"], record["version"]))
            conn.execute("UPDATE datasets SET current_version = ?, updated_at = ? WHERE id = ?", (record["previous_version"], db.now(), record["dataset"]))
            previous = db.row(conn, "SELECT tables FROM versions WHERE dataset_id = ? AND number = ?", (record["dataset"], record["previous_version"]))
            if previous:
                restored = iceberg.load(cat, record["table"]).current_snapshot()
                tables = [{**t, "snapshot_id": restored.snapshot_id if restored and t["identifier"] == record["table"] else t.get("snapshot_id")}
                          for t in db.loads(previous["tables"], [])]
                conn.execute("UPDATE versions SET tables = ? WHERE dataset_id = ? AND number = ?", (db.dumps(tables), record["dataset"], record["previous_version"]))
    with db.connect() as conn:
        conn.execute("UPDATE actions SET status = 'undone' WHERE id = ?", (action_id,))
    audit.record("action.undo", record.get("dataset", ""), action_id=action_id, kind=action["kind"])
    return get_action(action_id)


def reject(action_id: str) -> dict:
    action = get_action(action_id)
    if action["status"] != "proposed":
        raise BadRequest("Only a proposed action can be rejected.")
    with db.connect() as conn:
        conn.execute("UPDATE actions SET status = 'rejected' WHERE id = ?", (action_id,))
    audit.record("action.reject", action["payload"].get("target", ""), action_id=action_id)
    return get_action(action_id)
