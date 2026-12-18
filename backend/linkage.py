"""Linkage: every new or changed dataset is compared with everything already in the catalog.

What is found, and how (all from fingerprints, so it is explainable and cheap):

- duplicate: the same file (SHA-256), the same rows (row MinHash Jaccard >= 0.9), or a
  near-identical document (text shingle Jaccard >= 0.8).
- version_of: the same columns with overlapping but not identical rows.
- similar: the same or similar columns (name Jaccard), similar documents (entity Jaccard).
- joinable / foreign_key: a column whose values are contained in another's. When the other
  column is a key (unique, non-null), it is a foreign key.
- mentions: a document whose text contains values of a table column (customer names, codes).

Each link has a confidence in [0, 1] and evidence (the measures and example values). Links
below IMPORTFLOW_LINK_REVIEW_BELOW (0.35) are not kept. Nothing is ever merged here: when the
right step is unclear (two candidate join keys, same columns with conflicting types, a
duplicate or a new version, append or keep apart), a guidance request asks a person, unless
an earlier answer to the same kind of case (a learned rule) already says what to do.
"""

import hashlib
import logging
import re

from backend import catalog, db, fingerprint, guidance
from backend.settings import link_confident_at, link_review_below

log = logging.getLogger("importflow.linkage")
_NAME_TOKEN = re.compile(r"[a-z0-9]+")
_GENERIC = {"id", "name", "value", "date", "type", "code", "status", "description", "amount", "total", "notes", "c0", "c1", "c2"}


# --- fingerprinting -------------------------------------------------------------------------

def _current(dataset_id: str) -> tuple[dict, dict | None]:
    with db.connect() as conn:
        dataset = db.row(conn, "SELECT * FROM datasets WHERE id = ?", (dataset_id,))
        version = db.row(conn, "SELECT * FROM versions WHERE dataset_id = ? AND number = ?", (dataset_id, dataset["current_version"])) if dataset else None
    return dataset, version


def fingerprint_dataset(dataset_id: str) -> dict[str, dict]:
    dataset, version = _current(dataset_id)
    if dataset is None or version is None or dataset["origin"] == "view":
        return {}
    tables = db.loads(version["tables"], [])
    prints: list[dict] = []
    if dataset["kind"] == "structured":
        for entry in tables:
            data = catalog.read_table(entry, limit=fingerprint.sample_rows())
            for name in data.column_names:
                item = fingerprint.column(name, data.column(name))
                item["column_name"] = f"{entry['name']}.{name}"
                prints.append(item)
            rows = fingerprint.rows_signature(data)
            rows["column_name"] = f"{entry['name']}.{fingerprint.ROWS_KEY}"
            prints.append(rows)
    else:
        pages = next((t for t in tables if t["name"].endswith("__pages")), None)
        text = ""
        if pages is not None:
            data = catalog.read_table(pages, limit=fingerprint.sample_rows())
            text = "\n".join(str(t or "") for t in data.column("text").to_pylist())
        language = (db.loads(version["extraction"], {}).get("insight") or {}).get("language", "")
        prints.extend(fingerprint.document(text, version["sha256"], language))
    fingerprint.save(dataset_id, version["id"], prints)
    return {p["column_name"]: p for p in prints}


# --- comparisons ----------------------------------------------------------------------------

def _tokens(name: str) -> set[str]:
    return set(_NAME_TOKEN.findall(name.split(".")[-1].lower()))


def _name_similarity(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    if a.split(".")[-1].lower() == b.split(".")[-1].lower():
        return 1.0
    return len(ta & tb) / len(ta | tb)


def _compatible(a: dict, b: dict) -> bool:
    numeric = {"integer", "number"}
    return a["data_type"] == b["data_type"] or (a["data_type"] in numeric and b["data_type"] in numeric) or "text" in (a["data_type"], b["data_type"])


def _tables(prints: dict[str, dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for name, item in prints.items():
        table, _, column = name.rpartition(".")
        if column not in (fingerprint.ROWS_KEY, fingerprint.TEXT_KEY, fingerprint.ENTITIES_KEY):
            out.setdefault(table, []).append(item)
    return out


def schema_signature(columns: list[str]) -> str:
    names = sorted({c.split(".")[-1].lower() for c in columns})
    return hashlib.sha1(",".join(names).encode()).hexdigest()[:16]


def _join_candidates(a_prints: dict, b_prints: dict) -> list[dict]:
    found = []
    for a_name, a in a_prints.items():
        if a_name.rpartition(".")[2].startswith("__") or a["distinct_count"] < 3:
            continue
        for b_name, b in b_prints.items():
            if b_name.rpartition(".")[2].startswith("__") or b["distinct_count"] < 3 or not _compatible(a, b):
                continue
            a_in_b = fingerprint.containment(a["sample"], a["distinct_count"], b["sample"])
            b_in_a = fingerprint.containment(b["sample"], b["distinct_count"], a["sample"])
            best = max(a_in_b, b_in_a)
            if best < 0.5:
                continue
            names = _name_similarity(a_name, b_name)
            numeric = a["data_type"] in ("integer", "number")
            small_range = numeric and max(a["distinct_count"], b["distinct_count"]) < 50 and names < 0.5
            if small_range or (a["data_type"] == "boolean"):
                continue
            # Which side refers to which: the side whose values sit inside the other's key.
            child, parent, contained = (a_name, b_name, a_in_b) if a_in_b >= b_in_a else (b_name, a_name, b_in_a)
            parent_print = b if parent == b_name else a
            kind = "foreign_key" if parent_print["is_key"] and contained >= 0.8 else "joinable"
            confidence = min(1.0, 0.55 * contained + 0.25 * names + (0.2 if parent_print["is_key"] else 0.0))
            if numeric and names < 0.3:
                confidence *= 0.7
            found.append({
                "kind": kind, "a_column": a_name, "b_column": b_name, "confidence": round(confidence, 3),
                "evidence": {"containment": round(contained, 3), "a_in_b": round(a_in_b, 3), "b_in_a": round(b_in_a, 3),
                             "jaccard": round(fingerprint.jaccard(a["minhash"], b["minhash"]), 3), "name_similarity": round(names, 3),
                             "child": child, "parent": parent, "parent_is_key": parent_print["is_key"],
                             "examples": sorted(set(a["sample"]) & set(b["sample"]))[:5]},
            })
    return sorted(found, key=lambda x: -x["confidence"])


def _table_relations(a_prints: dict, b_prints: dict) -> list[dict]:
    """Same-shape comparisons between each table of A and each table of B."""
    out = []
    a_tables, b_tables = _tables(a_prints), _tables(b_prints)
    for a_table, a_cols in a_tables.items():
        for b_table, b_cols in b_tables.items():
            a_names = {c["column_name"].split(".")[-1].lower(): c for c in a_cols}
            b_names = {c["column_name"].split(".")[-1].lower(): c for c in b_cols}
            shared = set(a_names) & set(b_names)
            name_jaccard = len(shared) / len(set(a_names) | set(b_names))
            if name_jaccard < 0.4:
                continue
            conflicts = [n for n in shared if not _compatible(a_names[n], b_names[n]) or (
                a_names[n]["data_type"] != b_names[n]["data_type"] and "text" not in (a_names[n]["data_type"], b_names[n]["data_type"])
                and {a_names[n]["data_type"], b_names[n]["data_type"]} != {"integer", "number"})]
            value_similarity = sum(fingerprint.jaccard(a_names[n]["minhash"], b_names[n]["minhash"]) for n in shared) / max(1, len(shared))
            a_rows, b_rows = a_prints.get(f"{a_table}.{fingerprint.ROWS_KEY}"), b_prints.get(f"{b_table}.{fingerprint.ROWS_KEY}")
            row_overlap = fingerprint.jaccard(a_rows["minhash"], b_rows["minhash"]) if a_rows and b_rows and name_jaccard == 1.0 else 0.0
            out.append({
                "a_table": a_table, "b_table": b_table, "name_jaccard": round(name_jaccard, 3), "shared": sorted(shared),
                "only_a": sorted(set(a_names) - set(b_names)), "only_b": sorted(set(b_names) - set(a_names)), "conflicts": sorted(conflicts),
                "value_similarity": round(value_similarity, 3), "row_overlap": round(row_overlap, 3),
                "a_rows": a_rows["rows"] if a_rows else 0, "b_rows": b_rows["rows"] if b_rows else 0,
                "signature": schema_signature(list(a_names)) + ":" + schema_signature(list(b_names)),
            })
    return out


def _mentions(doc_prints: dict, table_prints: dict) -> list[dict]:
    text = doc_prints.get(fingerprint.TEXT_KEY)
    if not text or not text["sample"]:
        return []
    terms = set(text["sample"])
    entities = set((doc_prints.get(fingerprint.ENTITIES_KEY) or {}).get("sample", []))
    out = []
    for name, item in table_prints.items():
        if name.rpartition(".")[2].startswith("__") or item["data_type"] not in ("text", "integer") or item["distinct_count"] < 2:
            continue
        values = [v for v in item["sample"] if len(v) >= 3 and not (v.isdigit() and len(v) < 4)]
        if not values:
            continue
        matched = [v for v in values if v in terms]
        if len(matched) < 2:
            continue
        share = len(matched) / len(values)
        strong = [v for v in matched if v in entities or not v.isalpha() or " " in v]
        confidence = min(1.0, 0.3 + 0.5 * min(1.0, share * 2) + 0.2 * min(1.0, len(strong) / 3))
        if share < 0.1 and len(strong) < 3:
            continue
        out.append({"kind": "mentions", "column": name, "confidence": round(confidence, 3),
                    "evidence": {"matched": len(matched), "of": len(values), "share": round(share, 3), "examples": matched[:8],
                                 "entity_matches": strong[:8]}})
    return sorted(out, key=lambda x: -x["confidence"])


# --- storing results ------------------------------------------------------------------------

def _save(kind: str, a: str, a_col: str, b: str, b_col: str, confidence: float, evidence: dict, status: str = "suggested") -> None:
    if confidence < link_review_below():
        return
    with db.connect() as conn:
        existing = db.row(conn, "SELECT id, status FROM relationships WHERE kind = ? AND ((a_dataset = ? AND a_column = ? AND b_dataset = ? AND b_column = ?) "
                          "OR (a_dataset = ? AND a_column = ? AND b_dataset = ? AND b_column = ?))", (kind, a, a_col, b, b_col, b, b_col, a, a_col))
        if existing:
            keep = existing["status"] if existing["status"] in ("confirmed", "rejected") else status
            conn.execute("UPDATE relationships SET confidence = ?, evidence = ?, status = ?, updated_at = ? WHERE id = ?",
                         (confidence, db.dumps(evidence), keep, db.now(), existing["id"]))
        else:
            conn.execute(
                "INSERT INTO relationships (id, kind, a_dataset, a_column, b_dataset, b_column, confidence, evidence, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (db.new_id("r"), kind, a, a_col, b, b_col, confidence, db.dumps(evidence), status, db.now(), db.now()),
            )


def _sha_duplicates(dataset: dict, version: dict) -> list[str]:
    with db.connect() as conn:
        same = db.rows(conn, "SELECT DISTINCT dataset_id FROM versions WHERE sha256 = ? AND dataset_id != ?", (version["sha256"], dataset["id"]))
    for other in same:
        _save("duplicate", dataset["id"], "", other["dataset_id"], "", 1.0, {"reason": "identical file", "sha256": version["sha256"]})
    return [o["dataset_id"] for o in same]


def _others(dataset_id: str) -> list[dict]:
    with db.connect() as conn:
        return db.rows(conn, "SELECT d.* FROM datasets d WHERE d.id != ? AND d.origin != 'view' AND EXISTS "
                       "(SELECT 1 FROM fingerprints f WHERE f.dataset_id = d.id) ORDER BY d.updated_at DESC LIMIT 2000", (dataset_id,))


def run(dataset_id: str) -> dict:
    """Fingerprint a dataset and compare it with every other one. Safe to run again at any time."""
    dataset, version = _current(dataset_id)
    if dataset is None or version is None or dataset["origin"] == "view":
        return {"links": 0}
    started = db.now()
    mine = fingerprint_dataset(dataset_id)
    identical = _sha_duplicates(dataset, version)
    count = len(identical)
    questions: list = []
    compared = []
    for other in _others(dataset_id):
        compared.append(other["id"])
        if other["id"] in identical:
            continue
        theirs = fingerprint.load(other["id"])
        if not theirs:
            continue
        if dataset["kind"] == other["kind"] == "structured":
            count += _compare_structured(dataset, mine, other, theirs, other["id"] in identical, questions)
        elif dataset["kind"] == other["kind"] == "unstructured":
            count += _compare_documents(dataset, mine, other, theirs, other["id"] in identical)
        elif dataset["kind"] == "unstructured":
            count += _record_mentions(dataset, mine, other, theirs)
        else:
            count += _record_mentions(other, theirs, dataset, mine)
    _prune(dataset_id, compared, started)
    _ask_best(dataset, questions)
    from backend import grouping

    grouping.refresh()
    return {"links": count}


def _prune(dataset_id: str, compared: list[str], started: float) -> None:
    """Drop suggested links with the datasets just compared that this run no longer found (for example after a replace).
    Confirmed and rejected links are people's decisions and are kept."""
    with db.connect() as conn:
        for start in range(0, len(compared), 500):
            chunk = compared[start:start + 500]
            marks = ",".join("?" * len(chunk))
            conn.execute(f"DELETE FROM relationships WHERE status = 'suggested' AND updated_at < ? AND "
                         f"((a_dataset = ? AND b_dataset IN ({marks})) OR (b_dataset = ? AND a_dataset IN ({marks})))",
                         (started, dataset_id, *chunk, dataset_id, *chunk))


def _ask_best(dataset: dict, questions: list) -> None:
    """Ask about one candidate only: the most specific kind of question, and within it the most similar, largest dataset.

    A new file can look like several existing ones (for example after earlier merges). Asking, or applying a
    learned rule, once per candidate would merge the same rows into each of them, so only the best is asked.
    Pairs that a person (or a rule) already decided are never asked about again."""
    open_questions = [q for q in questions if not guidance.pair_decided(dataset["id"], q[1]["id"])]
    for kind in ("duplicate_or_version", "schema_conflict", "merge"):
        candidates = [q for q in open_questions if q[0] == kind]
        if candidates:
            _, other, rel, confidence = max(candidates, key=lambda q: (q[3], q[2]["b_rows"], -q[1]["created_at"]))
            getattr(guidance, f"ask_{kind}")(dataset, other, rel, confidence)
            return


def _compare_structured(dataset: dict, mine: dict, other: dict, theirs: dict, identical: bool, questions: list) -> int:
    count = 0
    confident = link_confident_at()
    copies_a, copies_b = set(), set()
    for rel in _table_relations(mine, theirs):
        same_schema = rel["name_jaccard"] == 1.0 and not rel["conflicts"]
        evidence = {**rel, "same_schema": same_schema}
        if identical:
            continue
        if same_schema and rel["row_overlap"] >= 0.9:
            _save("duplicate", dataset["id"], rel["a_table"], other["id"], rel["b_table"], rel["row_overlap"], {**evidence, "reason": "same rows"})
            copies_a.add(rel["a_table"])
            copies_b.add(rel["b_table"])
            count += 1
            continue
        if same_schema and rel["row_overlap"] >= 0.05:
            confidence = round(0.5 + 0.4 * rel["row_overlap"], 3)
            _save("version_of", dataset["id"], rel["a_table"], other["id"], rel["b_table"], confidence, {**evidence, "reason": "same columns, overlapping rows"})
            questions.append(("duplicate_or_version", other, rel, confidence))
            count += 1
            continue
        similarity = round(0.6 * rel["name_jaccard"] + 0.4 * rel["value_similarity"], 3)
        if rel["conflicts"]:
            _save("similar", dataset["id"], rel["a_table"], other["id"], rel["b_table"], similarity, {**evidence, "reason": "similar columns with conflicting types"})
            questions.append(("schema_conflict", other, rel, similarity))
        elif same_schema:
            similarity = max(similarity, 0.75)
            _save("similar", dataset["id"], rel["a_table"], other["id"], rel["b_table"], similarity, {**evidence, "reason": "same columns, different rows"})
            questions.append(("merge", other, rel, similarity))
        else:
            _save("similar", dataset["id"], rel["a_table"], other["id"], rel["b_table"], similarity, {**evidence, "reason": "similar columns"})
        count += 1
    # Columns of two copies of the same table match each other trivially; those joins say nothing.
    joins = [j for j in _join_candidates(mine, theirs) if j["confidence"] >= link_review_below()
             and not (j["a_column"].rpartition(".")[0] in copies_a and j["b_column"].rpartition(".")[0] in copies_b)]
    by_child = [j for j in joins if j["evidence"]["name_similarity"] < 1.0 or j["confidence"] < confident]
    for join in joins:
        a_is_child = join["evidence"]["child"] == join["a_column"]
        _save(join["kind"], dataset["id"], join["a_column"], other["id"], join["b_column"], join["confidence"],
              {**join["evidence"], "direction": "a references b" if a_is_child else "b references a"})
        count += 1
    if len(joins) >= 2 and joins[0]["confidence"] < confident and joins[0]["confidence"] - joins[1]["confidence"] < 0.1 and by_child:
        guidance.ask_join_key(dataset, other, joins[:4])
    return count


def _compare_documents(dataset: dict, mine: dict, other: dict, theirs: dict, identical: bool) -> int:
    if identical:
        return 0
    a_text, b_text = mine.get(fingerprint.TEXT_KEY), theirs.get(fingerprint.TEXT_KEY)
    a_ent, b_ent = mine.get(fingerprint.ENTITIES_KEY), theirs.get(fingerprint.ENTITIES_KEY)
    text_similarity = fingerprint.jaccard(a_text["minhash"], b_text["minhash"]) if a_text and b_text else 0.0
    entity_similarity = fingerprint.jaccard(a_ent["minhash"], b_ent["minhash"]) if a_ent and b_ent else 0.0
    shared = sorted(set(a_ent["sample"]) & set(b_ent["sample"]))[:10] if a_ent and b_ent else []
    evidence = {"text_jaccard": round(text_similarity, 3), "entity_jaccard": round(entity_similarity, 3), "shared_entities": shared}
    if text_similarity >= 0.8:
        _save("duplicate", dataset["id"], "", other["id"], "", round(text_similarity, 3), {**evidence, "reason": "near-identical text"})
        return 1
    if text_similarity >= 0.4:
        _save("version_of", dataset["id"], "", other["id"], "", round(0.4 + text_similarity / 2, 3), {**evidence, "reason": "much of the text is shared"})
        return 1
    confidence = round(max(entity_similarity, text_similarity) * 0.9 + (0.1 if len(shared) >= 3 else 0), 3)
    if confidence >= link_review_below():
        _save("similar", dataset["id"], "", other["id"], "", confidence, {**evidence, "reason": "shared entities"})
        return 1
    return 0


def _record_mentions(doc: dict, doc_prints: dict, table: dict, table_prints: dict) -> int:
    found = _mentions(doc_prints, table_prints)
    for item in found[:5]:
        _save("mentions", doc["id"], "", table["id"], item["column"], item["confidence"], item["evidence"])
    return len(found[:5])


# --- reading --------------------------------------------------------------------------------

def public(item: dict, names: dict) -> dict:
    return {
        "id": item["id"], "kind": item["kind"], "confidence": item["confidence"], "status": item["status"],
        "a": {"dataset_id": item["a_dataset"], "name": names.get(item["a_dataset"], ""), "column": item["a_column"]},
        "b": {"dataset_id": item["b_dataset"], "name": names.get(item["b_dataset"], ""), "column": item["b_column"]},
        "evidence": db.loads(item["evidence"], {}), "decided_by": item["decided_by"], "reason": item["reason"],
        "created_at": item["created_at"], "updated_at": item["updated_at"],
    }


def list_relationships(dataset_id: str = "", include_rejected: bool = False, min_confidence: float = 0.0) -> list[dict]:
    from backend import access

    with db.connect() as conn:
        visible = access.visible_ids(conn)
        names = {r["id"]: r["name"] for r in db.rows(conn, "SELECT id, name FROM datasets")}
        if dataset_id:
            dataset_id = access.get_visible(conn, dataset_id)["id"]
            items = db.rows(conn, "SELECT * FROM relationships WHERE (a_dataset = ? OR b_dataset = ?) ORDER BY confidence DESC", (dataset_id, dataset_id))
        else:
            items = db.rows(conn, "SELECT * FROM relationships ORDER BY confidence DESC LIMIT 5000")
    return [public(i, names) for i in items if i["a_dataset"] in visible and i["b_dataset"] in visible
            and (include_rejected or i["status"] != "rejected") and i["confidence"] >= min_confidence]


def graph() -> dict:
    """Nodes (datasets the caller can see) and edges (links between them), for the relationship view."""
    from backend import access

    from backend import catalog

    links = list_relationships()
    shape: dict[str, dict] = {}
    for table in catalog.readable_tables():
        item = shape.setdefault(table["dataset"]["id"], {"tables": 0, "rows": 0, "columns": 0})
        item["tables"] += 1
        item["rows"] += int(table["entry"].get("rows") or 0)
        item["columns"] += len(table["columns"])
    with db.connect() as conn:
        where, params = access.visible_sql("d")
        nodes = [{"id": d["id"], "name": d["name"], "kind": d["kind"], "origin": d["origin"], **shape.get(d["id"], {"tables": 0, "rows": 0, "columns": 0})}
                 for d in db.rows(conn, f"SELECT d.id, d.name, d.kind, d.origin FROM datasets d WHERE {where} ORDER BY d.name", params)]
    return {"nodes": nodes, "edges": links}


def decide(relationship_id: str, status: str, reason: str = "") -> dict:
    """Confirm or reject a link. The decision is kept when linkage runs again."""
    from backend import access, audit, security
    from backend.errors import BadRequest, NotFound

    if status not in ("confirmed", "rejected", "suggested"):
        raise BadRequest("status must be confirmed, rejected or suggested.")
    with db.connect() as conn:
        item = db.row(conn, "SELECT * FROM relationships WHERE id = ?", (relationship_id,))
        if item is None or not {item["a_dataset"], item["b_dataset"]} <= access.visible_ids(conn):
            raise NotFound("There is no such link.")
        access.get_editable(conn, item["a_dataset"])
        conn.execute("UPDATE relationships SET status = ?, decided_by = ?, reason = ?, updated_at = ? WHERE id = ?",
                     (status, security.new_owner(), str(reason or "")[:500], db.now(), relationship_id))
    audit.record("link.decide", item["a_dataset"], relationship=relationship_id, kind=item["kind"], status=status, reason=str(reason or "")[:500],
                 other=item["b_dataset"])
    from backend import grouping

    grouping.refresh()
    return next(r for r in list_relationships(include_rejected=True) if r["id"] == relationship_id)
