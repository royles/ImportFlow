"""Guidance: ask a person when the right step is unclear, remember the answer, never block.

A guidance request has a question, the evidence, options each with a confidence, a
recommended option, and always "Keep standalone". Data is already stored when a request
is made; until it is answered the dataset simply stays on its own.

Each request has a signature describing the kind of case (for example: these two column
sets, duplicate or new version?). When someone answers and chooses to remember it, the
answer becomes a rule, and later cases with the same signature are decided by the rule
and recorded as such, instead of being asked again. Rules can be listed and removed, and
any answer can be revisited: its effect is undone where possible and the request reopens.

With IMPORTFLOW_AUTO_APPLY_CONFIDENCE above 0, a recommended option at or above that
confidence is applied without asking (never "Keep standalone", which needs no action).
"""

import hashlib

from backend import access, audit, db, security
from backend.errors import BadRequest, NotFound
from backend.settings import auto_apply_at

KEEP = {"id": "keep_standalone", "label": "Keep standalone", "description": "Leave the datasets separate. Nothing is changed."}
KINDS = ("classification", "duplicate_or_version", "schema_conflict", "merge", "join_key")


def _signature(kind: str, *parts: str) -> str:
    return kind + ":" + hashlib.sha1("|".join(parts).encode()).hexdigest()[:20]


def _subject_key(kind: str, datasets: list[str], extra: str = "") -> str:
    return f"{kind}:{','.join(sorted(datasets))}:{extra}"


def _ask(kind: str, signature: str, question: str, datasets: list[str], subject: dict, evidence: dict, options: list[dict], recommended: str) -> dict | None:
    options = [*options, KEEP] if not any(o["id"] == KEEP["id"] for o in options) else options
    subject = {**subject, "key": _subject_key(kind, datasets, subject.get("extra", ""))}
    with db.connect() as conn:
        existing = db.row(conn, "SELECT * FROM guidance WHERE kind = ? AND subject LIKE ? ORDER BY created_at DESC LIMIT 1",
                          (kind, f'%"key": "{subject["key"]}"%'))
        if existing and existing["status"] == "answered":
            return None
        if existing:
            if db.loads(existing["datasets"], []) != datasets:
                return None
            conn.execute("UPDATE guidance SET evidence = ?, options = ?, recommended = ? WHERE id = ?",
                         (db.dumps(evidence), db.dumps(options), recommended, existing["id"]))
            return None
        rule = db.row(conn, "SELECT * FROM rules WHERE signature = ?", (signature,))
        gid = db.new_id("g")
        conn.execute(
            "INSERT INTO guidance (id, kind, signature, question, datasets, subject, evidence, options, recommended, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (gid, kind, signature, question, db.dumps(datasets), db.dumps(subject), db.dumps(evidence), db.dumps(options), recommended, db.now()),
        )
    chosen = next((o for o in options if o["id"] == recommended), None)
    if rule and any(o["id"] == rule["answer"] for o in options):
        with db.connect() as conn:
            conn.execute("UPDATE rules SET uses = uses + 1 WHERE signature = ?", (signature,))
        _decide(gid, rule["answer"], f"Decided by a rule learned from an earlier answer: {rule['reason']}".strip(), "rule", remember=False)
    elif auto_apply_at() > 0 and chosen and chosen["id"] != KEEP["id"] and chosen.get("confidence", 0) >= auto_apply_at():
        _decide(gid, chosen["id"], f"Applied automatically: confidence {chosen['confidence']:.2f} is at or above {auto_apply_at():.2f}.", "auto", remember=False)
    else:
        audit.record("guidance.ask", datasets[0] if datasets else "", guidance=gid, kind=kind)
    return get(gid, check=False)


def pair_decided(a: str, b: str) -> bool:
    """Whether two datasets were already asked about (open or answered), or combined by an action."""
    pattern_a, pattern_b = f'%"{a}"%', f'%"{b}"%'
    with db.connect() as conn:
        asked = conn.execute("SELECT 1 FROM guidance WHERE kind IN ('duplicate_or_version', 'schema_conflict', 'merge') AND datasets LIKE ? AND datasets LIKE ?",
                             (pattern_a, pattern_b)).fetchone()
        acted = conn.execute("SELECT 1 FROM actions WHERE status = 'applied' AND datasets LIKE ? AND datasets LIKE ?", (pattern_a, pattern_b)).fetchone()
    return bool(asked or acted)


# --- the questions --------------------------------------------------------------------------

def _names(*dataset_ids: str) -> dict:
    with db.connect() as conn:
        return {r["id"]: r["name"] for r in db.rows(conn, f"SELECT id, name FROM datasets WHERE id IN ({','.join('?' * len(dataset_ids))})", dataset_ids)}


def ask_classification(dataset_id: str, filename: str, classification: dict) -> dict | None:
    alternatives = classification.get("alternatives") or []
    options = [{"id": "keep", "label": f"Keep as {classification['label']}", "confidence": classification["confidence"],
                "description": f"Stored as {classification['kind']} data."}]
    for alt in alternatives[:2]:
        options.append({"id": f"convert:{alt['format']}", "label": f"Also load it as {alt['label']}", "confidence": alt["confidence"],
                        "description": f"Creates a second, {alt['kind']} dataset from the same file. The first one is kept."})
    signature = _signature("classification", classification.get("extension", ""), classification["format"], ",".join(a["format"] for a in alternatives[:2]))
    question = f"{filename} could be {classification['label']} or {alternatives[0]['label'] if alternatives else 'something else'}. Which is right?"
    return _ask("classification", signature, question, [dataset_id], {"filename": filename}, {"classification": classification}, options, "keep")


def ask_duplicate_or_version(dataset: dict, other: dict, rel: dict, confidence: float) -> dict | None:
    names = _names(dataset["id"], other["id"])
    overlap = rel["row_overlap"]
    options = [
        {"id": "new_version", "label": f"Make it the new version of {names[other['id']]}", "confidence": round(confidence, 2),
         "description": f"{names[other['id']]} is replaced by these rows as a new version; the old version stays in its history and this can be undone."},
        {"id": "append", "label": f"Append the new rows to {names[other['id']]}", "confidence": round(0.3 + 0.3 * (1 - overlap), 2),
         "description": "Adds these rows to the existing table as a new version (rows already there may repeat)."},
        {"id": "duplicate", "label": "Mark as a duplicate", "confidence": round(overlap, 2), "description": "Records that both hold mostly the same rows."},
    ]
    recommended = max(options, key=lambda o: o["confidence"])["id"]
    question = (f"{names[dataset['id']]} has the same columns as {names[other['id']]} and about {overlap:.0%} of the same rows. "
                "Is it a new version, more rows, or a duplicate?")
    return _ask("duplicate_or_version", _signature("duplicate_or_version", rel["signature"]), question, [dataset["id"], other["id"]],
                {"tables": [rel["a_table"], rel["b_table"]], "extra": rel["a_table"] + "|" + rel["b_table"]}, rel, options, recommended)


def ask_schema_conflict(dataset: dict, other: dict, rel: dict, similarity: float) -> dict | None:
    names = _names(dataset["id"], other["id"])
    options = [
        {"id": "unified_view", "label": "Create a unified view of both", "confidence": round(similarity * 0.8, 2),
         "description": "A read-only view that stacks both tables by column name; values that disagree in type are read as text."},
        {"id": "append", "label": f"Append into {names[other['id']]}", "confidence": round(similarity * 0.4, 2),
         "description": "Only works if the conflicting columns can be converted; otherwise it fails and nothing changes."},
    ]
    question = (f"{names[dataset['id']]} and {names[other['id']]} share columns ({', '.join(rel['shared'][:6])}) but disagree on the type of "
                f"{', '.join(rel['conflicts'][:4])}. How should they relate?")
    return _ask("schema_conflict", _signature("schema_conflict", rel["signature"]), question, [dataset["id"], other["id"]],
                {"tables": [rel["a_table"], rel["b_table"]], "extra": rel["a_table"] + "|" + rel["b_table"]}, rel, options, KEEP["id"])


def ask_merge(dataset: dict, other: dict, rel: dict, similarity: float) -> dict | None:
    names = _names(dataset["id"], other["id"])
    options = [
        {"id": "append", "label": f"Append into {names[other['id']]}", "confidence": round(min(0.95, similarity), 2),
         "description": "Adds these rows to the existing table as a new version. Can be undone."},
        {"id": "unified_view", "label": "Create a unified view of both", "confidence": round(similarity * 0.85, 2),
         "description": "Keeps both datasets and adds a read-only view that stacks them, with a _source column."},
    ]
    question = f"{names[dataset['id']]} has the same columns as {names[other['id']]} but different rows. Should they be combined?"
    return _ask("merge", _signature("merge", rel["signature"]), question, [dataset["id"], other["id"]],
                {"tables": [rel["a_table"], rel["b_table"]], "extra": rel["a_table"] + "|" + rel["b_table"]}, rel, options, "append")


def ask_join_key(dataset: dict, other: dict, joins: list[dict]) -> dict | None:
    names = _names(dataset["id"], other["id"])
    options = [{"id": f"join:{j['a_column']}|{j['b_column']}", "label": f"Join {j['a_column']} = {j['b_column']}", "confidence": j["confidence"],
                "description": f"{j['evidence']['containment']:.0%} of values match; e.g. {', '.join(map(str, j['evidence']['examples'][:3]))}"} for j in joins]
    signature = _signature("join_key", *sorted(o["id"].split(":", 1)[1].replace(dataset["slug"], "A").replace(other["slug"], "B") for o in options))
    question = f"{names[dataset['id']]} and {names[other['id']]} could be joined on more than one column. Which is the right key?"
    return _ask("join_key", signature, question, [dataset["id"], other["id"]], {}, {"candidates": joins}, options, options[0]["id"])


# --- answering ------------------------------------------------------------------------------

def _public(item: dict) -> dict:
    return {
        "id": item["id"], "kind": item["kind"], "question": item["question"], "datasets": db.loads(item["datasets"], []),
        "dataset_names": _names(*db.loads(item["datasets"], [])) if db.loads(item["datasets"], []) else {},
        "evidence": db.loads(item["evidence"], {}), "options": db.loads(item["options"], []), "recommended": item["recommended"],
        "status": item["status"], "answer": item["answer"], "reason": item["reason"], "decided_by": item["decided_by"],
        "decided_at": item["decided_at"], "created_at": item["created_at"], "effect": db.loads(item["subject"], {}).get("effect", {}),
        "signature": item["signature"],
    }


def _visible(conn, item: dict) -> bool:
    return set(db.loads(item["datasets"], [])) <= access.visible_ids(conn)


def get(gid: str, check: bool = True) -> dict:
    with db.connect() as conn:
        item = db.row(conn, "SELECT * FROM guidance WHERE id = ?", (gid,))
        if item is None or (check and not _visible(conn, item)):
            raise NotFound("There is no such guidance request.")
    return _public(item)


def list_guidance(status: str = "open", dataset_id: str = "") -> list[dict]:
    with db.connect() as conn:
        sql, params = "SELECT * FROM guidance", []
        if status in ("open", "answered"):
            sql, params = sql + " WHERE status = ?", [status]
        items = [i for i in db.rows(conn, sql + " ORDER BY created_at DESC LIMIT 500", tuple(params)) if _visible(conn, i)]
    if dataset_id:
        items = [i for i in items if dataset_id in db.loads(i["datasets"], [])]
    return [_public(i) for i in items]


def open_count() -> int:
    return len(list_guidance("open"))


def answer(gid: str, option: str, reason: str = "", remember: bool = True) -> dict:
    with db.connect() as conn:
        item = db.row(conn, "SELECT * FROM guidance WHERE id = ?", (gid,))
        if item is None or not _visible(conn, item):
            raise NotFound("There is no such guidance request.")
        datasets = db.loads(item["datasets"], [])
        if datasets:
            access.get_editable(conn, datasets[0])
    if item["status"] == "answered":
        raise BadRequest("This was already answered. Revisit it to change the answer.")
    return _decide(gid, option, reason, security.new_owner(), remember)


def _decide(gid: str, option: str, reason: str, decided_by: str, remember: bool) -> dict:
    with db.connect() as conn:
        item = db.row(conn, "SELECT * FROM guidance WHERE id = ?", (gid,))
    options = db.loads(item["options"], [])
    if not any(o["id"] == option for o in options):
        raise BadRequest(f"Choose one of: {', '.join(o['id'] for o in options)}.")
    effect = _apply(item, option)
    subject = {**db.loads(item["subject"], {}), "effect": effect}
    with db.connect() as conn:
        conn.execute("UPDATE guidance SET status = 'answered', answer = ?, reason = ?, decided_by = ?, decided_at = ?, subject = ? WHERE id = ?",
                     (option, str(reason or "")[:1000], decided_by, db.now(), db.dumps(subject), gid))
        if remember:
            conn.execute(
                "INSERT INTO rules (signature, kind, answer, reason, created_by, guidance_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (signature) DO UPDATE SET answer = excluded.answer, reason = excluded.reason, created_by = excluded.created_by, "
                "guidance_id = excluded.guidance_id",
                (item["signature"], item["kind"], option, str(reason or "")[:500], decided_by, gid, db.now()),
            )
    datasets = db.loads(item["datasets"], [])
    audit.record("guidance.answer", datasets[0] if datasets else "", guidance=gid, kind=item["kind"], answer=option, reason=str(reason or "")[:500],
                 decided_by=decided_by, remembered=remember, effect=effect)
    return get(gid, check=False)


def _apply(item: dict, option: str) -> dict:
    from backend import grouping, ingest

    datasets = db.loads(item["datasets"], [])
    evidence = db.loads(item["evidence"], {})
    kind = item["kind"]
    if option == KEEP["id"] or option in ("keep",):
        _set_links(datasets, ("version_of", "similar", "joinable", "foreign_key") if kind != "classification" else (), "rejected")
        return {"kept": True}
    if kind == "classification" and option.startswith("convert:"):
        created = ingest.reimport(datasets[0], option.split(":", 1)[1])
        return {"created_dataset": created}
    if kind == "join_key":
        a_col, b_col = option.split(":", 1)[1].split("|", 1)
        with db.connect() as conn:
            for cand in evidence.get("candidates", []):
                status = "confirmed" if (cand["a_column"], cand["b_column"]) == (a_col, b_col) else "rejected"
                conn.execute("UPDATE relationships SET status = ?, updated_at = ? WHERE kind IN ('joinable', 'foreign_key') AND "
                             "((a_column = ? AND b_column = ?) OR (a_column = ? AND b_column = ?))",
                             (status, db.now(), cand["a_column"], cand["b_column"], cand["b_column"], cand["a_column"]))
        return {"confirmed": [a_col, b_col]}
    if option == "duplicate":
        _set_links(datasets, ("duplicate", "version_of"), "confirmed")
        return {"confirmed": "duplicate"}
    if option in ("append", "new_version", "unified_view"):
        source, target = datasets[0], datasets[1]
        tables = evidence.get("a_table"), evidence.get("b_table")
        action = grouping.propose(option, [source, target], {"source": source, "target": target, "source_table": tables[0], "target_table": tables[1]},
                                  max((o.get("confidence", 0) for o in db.loads(item["options"], []) if o["id"] == option), default=0), evidence)
        applied = grouping.apply(action["id"])
        _set_links(datasets, ("version_of", "similar"), "confirmed")
        return {"action": applied["id"], "kind": option}
    raise BadRequest("That answer cannot be applied.")


def _set_links(datasets: list[str], kinds: tuple, status: str) -> None:
    if len(datasets) < 2 or not kinds:
        return
    a, b = datasets[0], datasets[1]
    with db.connect() as conn:
        conn.execute(f"UPDATE relationships SET status = ?, updated_at = ? WHERE kind IN ({','.join('?' * len(kinds))}) AND "
                     "((a_dataset = ? AND b_dataset = ?) OR (a_dataset = ? AND b_dataset = ?)) AND status NOT IN ('confirmed', 'rejected')",
                     (status, db.now(), *kinds, a, b, b, a))


def revisit(gid: str, forget_rule: bool = True) -> dict:
    """Undo an answer where possible and reopen the request."""
    from backend import grouping

    item = get(gid)
    with db.connect() as conn:
        if item["datasets"]:
            access.get_editable(conn, item["datasets"][0])
    if item["status"] != "answered":
        raise BadRequest("This request is still open.")
    effect = item["effect"] or {}
    if effect.get("action"):
        try:
            grouping.undo(effect["action"])
        except BadRequest as exc:
            if "already" not in str(exc):
                raise
    if len(item["datasets"]) >= 2:
        with db.connect() as conn:
            conn.execute("UPDATE relationships SET status = 'suggested', updated_at = ? WHERE ((a_dataset = ? AND b_dataset = ?) OR (a_dataset = ? AND b_dataset = ?))"
                         " AND status IN ('confirmed', 'rejected')", (db.now(), *item["datasets"][:2], *item["datasets"][:2][::-1]))
    with db.connect() as conn:
        raw = db.row(conn, "SELECT subject FROM guidance WHERE id = ?", (gid,))
        subject = {k: v for k, v in db.loads(raw["subject"], {}).items() if k != "effect"}
        conn.execute("UPDATE guidance SET status = 'open', answer = '', decided_by = '', decided_at = NULL, subject = ? WHERE id = ?", (db.dumps(subject), gid))
        if forget_rule:
            conn.execute("DELETE FROM rules WHERE guidance_id = ? OR signature = ?", (gid, item["signature"]))
    audit.record("guidance.revisit", item["datasets"][0] if item["datasets"] else "", guidance=gid, previous=item["answer"],
                 created_dataset_kept=effect.get("created_dataset", ""))
    return get(gid)


def list_rules() -> list[dict]:
    with db.connect() as conn:
        return db.rows(conn, "SELECT signature, kind, answer, reason, created_by, guidance_id, uses, created_at FROM rules ORDER BY created_at DESC")


def delete_rule(signature: str) -> None:
    if not security.is_admin():
        with db.connect() as conn:
            found = db.row(conn, "SELECT created_by FROM rules WHERE signature = ?", (signature,))
        if found and found["created_by"] != security.current_user():
            raise BadRequest("Only the person who taught a rule, or an admin, can remove it.")
    with db.connect() as conn:
        conn.execute("DELETE FROM rules WHERE signature = ?", (signature,))
    audit.record("guidance.rule_delete", "", signature=signature)
