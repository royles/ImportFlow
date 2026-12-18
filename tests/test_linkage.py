"""Linkage across a CSV, a spreadsheet and a PDF; guidance that asks, learns and can be revisited; collections and undo."""

import samples
from backend import fingerprint, guidance, linkage
from conftest import load


def _links(client):
    return client.get("/api/relationships").json()["relationships"]


def _find(links, kind, a_col="", b_col=""):
    for link in links:
        cols = {link["a"]["column"], link["b"]["column"]}
        if link["kind"] == kind and (not a_col or a_col in cols) and (not b_col or b_col in cols):
            return link
    return None


def test_csv_spreadsheet_and_pdf_are_linked(client, files):
    customers = load(client, samples.customers_csv(files), name="Customers")["dataset"]
    orders = load(client, samples.orders_xlsx(files), name="Orders")["dataset"]
    invoice = load(client, samples.invoice_pdf(files), name="Invoice")["dataset"]
    links = _links(client)

    fk = _find(links, "foreign_key", "orders__orders.customer_id", "customers.customer_id")
    assert fk is not None, links
    assert fk["confidence"] >= 0.8
    assert fk["evidence"]["parent"] == "customers.customer_id" and fk["evidence"]["parent_is_key"]
    assert "c-1001" in fk["evidence"]["examples"]

    mention = _find(links, "mentions", b_col="customers.name")
    assert mention is not None and mention["a"]["dataset_id"] == invoice["id"]
    assert "acme corp" in mention["evidence"]["examples"]

    graph = client.get("/api/graph").json()
    assert {n["id"] for n in graph["nodes"]} == {customers["id"], orders["id"], invoice["id"]}
    collections = client.get("/api/collections").json()["collections"]
    assert len(collections) == 1 and len(collections[0]["members"]) == 3 and collections[0]["status"] == "proposed"

    detail = client.get(f"/api/datasets/{orders['id']}/relationships").json()["relationships"]
    assert any(l["kind"] == "foreign_key" for l in detail)


def test_unrelated_data_stays_standalone_without_questions(client, files):
    load(client, samples.customers_csv(files), name="Customers")
    load(client, samples.regions_ods(files), name="Regions")
    assert _links(client) == []
    assert client.get("/api/guidance/count").json()["open"] == 0
    assert client.get("/api/collections").json()["collections"] == []


def test_duplicate_or_new_version_is_asked_and_never_blocks(client, files):
    first = load(client, samples.customers_csv(files), name="Customers")["dataset"]
    newer = samples.CUSTOMERS[:6] + [("C-1009", "Cyberdyne", "Hull", "x@cyberdyne.example"), ("C-1010", "Tyrell", "Kent", "y@tyrell.example")]
    second = load(client, samples.customers_csv(files, "customers_march.csv", newer), name="Customers March")["dataset"]
    assert second["rows"] == 8  # stored straight away, standalone until someone answers
    open_items = client.get("/api/guidance").json()["guidance"]
    assert len(open_items) == 1
    item = open_items[0]
    assert item["kind"] == "duplicate_or_version" and item["datasets"] == [second["id"], first["id"]]
    assert item["recommended"] == "new_version"
    assert {o["id"] for o in item["options"]} >= {"new_version", "append", "duplicate", "keep_standalone"}
    assert 0.4 < item["evidence"]["row_overlap"] < 0.8
    assert _find(_links(client), "version_of") is not None

    answered = client.post(f"/api/guidance/{item['id']}/answer", json={"option": "new_version", "reason": "monthly refresh"}).json()
    assert answered["status"] == "answered" and answered["effect"]["kind"] == "new_version"
    target = client.get(f"/api/datasets/{first['id']}").json()
    assert target["current_version"] == 2 and target["rows"] == 8
    assert target["versions"][0]["lineage"]["from_dataset"] == second["id"]
    assert client.get(f"/api/datasets/{second['id']}").status_code == 200  # the source is kept

    reopened = client.post(f"/api/guidance/{item['id']}/revisit", json={}).json()
    assert reopened["status"] == "open"
    assert client.get(f"/api/datasets/{first['id']}").json()["current_version"] == 1


def test_merge_answers_are_learned_as_rules_and_not_asked_again(client, files):
    base = load(client, samples.customers_csv(files), name="Customers")["dataset"]
    north = [(f"C-2{i:03d}", f"Company {i}", "Leeds", f"c{i}@example.org") for i in range(8)]
    load(client, samples.customers_csv(files, "north.csv", north), name="Customers North")
    item = client.get("/api/guidance").json()["guidance"][0]
    assert item["kind"] == "merge" and item["recommended"] == "append"
    reply = client.post(f"/api/guidance/{item['id']}/answer", json={"option": "append", "reason": "regional lists belong together", "remember": True})
    assert reply.status_code == 200
    assert client.get(f"/api/datasets/{base['id']}").json()["rows"] == 16
    rules = client.get("/api/rules").json()["rules"]
    assert rules[0]["answer"] == "append" and rules[0]["reason"] == "regional lists belong together"

    south = [(f"C-3{i:03d}", f"Firm {i}", "York", f"f{i}@example.net") for i in range(8)]
    load(client, samples.customers_csv(files, "south.csv", south), name="Customers South")
    assert client.get("/api/guidance/count").json()["open"] == 0
    decided = [g for g in client.get("/api/guidance?status=answered").json()["guidance"] if g["decided_by"] == "rule"]
    assert len(decided) == 1 and "learned" in decided[0]["reason"]
    assert client.get(f"/api/datasets/{base['id']}").json()["rows"] == 24  # appended once, into the best match only
    assert client.get("/api/rules").json()["rules"][0]["uses"] == 1

    # Undo must go newest first.
    blocked = client.post(f"/api/guidance/{item['id']}/revisit", json={})
    assert blocked.status_code == 400 and "newest first" in blocked.json()["detail"]
    client.post(f"/api/guidance/{decided[0]['id']}/revisit", json={})
    assert client.get(f"/api/datasets/{base['id']}").json()["rows"] == 16


def test_keep_standalone_rejects_the_link_and_is_remembered(client, files):
    load(client, samples.customers_csv(files), name="Customers")
    north = [(f"C-2{i:03d}", f"Company {i}", "Leeds", f"c{i}@example.org") for i in range(8)]
    load(client, samples.customers_csv(files, "north.csv", north), name="Customers North")
    item = client.get("/api/guidance").json()["guidance"][0]
    client.post(f"/api/guidance/{item['id']}/answer", json={"option": "keep_standalone", "reason": "different businesses"})
    similar = [l for l in client.get("/api/relationships?include_rejected=true").json()["relationships"] if l["kind"] == "similar"]
    assert similar and all(l["status"] == "rejected" for l in similar)
    assert client.get("/api/actions").json()["actions"] == []
    # Running matching again keeps the decision.
    client.post(f"/api/datasets/{item['datasets'][0]}/relink")
    assert client.get("/api/guidance/count").json()["open"] == 0


def test_unified_view_is_queryable_and_undoable(client, files):
    a = load(client, samples.customers_csv(files), name="Customers")["dataset"]
    north = [(f"C-2{i:03d}", f"Company {i}", "Leeds", f"c{i}@example.org") for i in range(8)]
    b = load(client, samples.customers_csv(files, "north.csv", north), name="Customers North")["dataset"]
    item = client.get("/api/guidance").json()["guidance"][0]
    answer = client.post(f"/api/guidance/{item['id']}/answer", json={"option": "unified_view", "remember": False}).json()
    action = client.get(f"/api/actions").json()["actions"][0]
    assert action["kind"] == "unified_view" and action["status"] == "applied"
    view_id = action["undo"]["view_dataset"]
    view = client.get(f"/api/datasets/{view_id}").json()
    assert view["origin"] == "view"
    rows = client.post("/api/query", json={"sql": f'SELECT _source, count(*) AS n FROM "{view["slug"]}" GROUP BY 1 ORDER BY 1'}).json()
    assert rows["rows"] == [["Customers", 8], ["Customers North", 8]], rows
    assert client.get(f"/api/datasets/{a['id']}").json()["rows"] == 8 and client.get(f"/api/datasets/{b['id']}").json()["rows"] == 8
    client.post(f"/api/actions/{action['id']}/undo")
    assert client.get(f"/api/datasets/{view_id}").status_code == 404
    assert answer["status"] == "answered"


def test_manual_actions_need_approval_and_collections_can_be_edited(client, files):
    a = load(client, samples.customers_csv(files), name="Customers")["dataset"]
    more = samples.customers_csv(files, "more.csv", [("C-9001", "Soylent", "Ely", "s@example.com"), ("C-9002", "Oscorp", "Rye", "o@example.com")])
    b = load(client, more, name="Extra customers")["dataset"]
    proposed = client.post("/api/actions", json={"kind": "append", "datasets": [b["id"], a["id"]]}).json()
    assert proposed["status"] == "proposed"
    assert client.get(f"/api/datasets/{a['id']}").json()["rows"] == 8
    client.post(f"/api/actions/{proposed['id']}/apply")
    assert client.get(f"/api/datasets/{a['id']}").json()["rows"] == 10
    client.post(f"/api/actions/{proposed['id']}/undo")
    assert client.get(f"/api/datasets/{a['id']}").json()["rows"] == 8
    made = client.post("/api/collections", json={"name": "CRM", "members": [a["id"], b["id"]]}).json()
    renamed = client.patch(f"/api/collections/{made['id']}", json={"name": "CRM data", "status": "active", "remove": [b["id"]]}).json()
    assert renamed["name"] == "CRM data" and [m["id"] for m in renamed["members"]] == [a["id"]]


def test_ambiguous_join_keys_raise_one_question():
    dataset = {"id": "d1", "slug": "a", "name": "A"}
    other = {"id": "d2", "slug": "b", "name": "B"}
    joins = [
        {"kind": "joinable", "a_column": "a.code", "b_column": "b.ref", "confidence": 0.62, "evidence": {"containment": 0.7, "examples": ["x"]}},
        {"kind": "joinable", "a_column": "a.alt", "b_column": "b.ref", "confidence": 0.58, "evidence": {"containment": 0.66, "examples": ["y"]}},
    ]
    from backend import db

    with db.connect() as conn:
        for d in (dataset, other):
            conn.execute("INSERT INTO datasets (id, name, slug, kind, owner, created_at, updated_at) VALUES (?, ?, ?, 'structured', 'admin', 0, 0)",
                         (d["id"], d["name"], d["slug"]))
    item = guidance.ask_join_key(dataset, other, joins)
    assert item["kind"] == "join_key" and item["recommended"] == "join:a.code|b.ref"
    assert [o["id"] for o in item["options"]][-1] == "keep_standalone"
    assert guidance.ask_join_key(dataset, other, joins) is None  # asked once


def test_minhash_estimates_jaccard_and_containment():
    a = [str(i) for i in range(1000)]
    b = [str(i) for i in range(500, 1500)]
    estimate = fingerprint.jaccard(fingerprint.minhash(a), fingerprint.minhash(b))
    assert abs(estimate - 1 / 3) < 0.15
    assert fingerprint.containment(a[600:700], 100, a) == 1.0
    assert fingerprint.normalise(" 42.0 ") == "42" and fingerprint.normalise(42.0) == "42" and fingerprint.normalise("N/A") is None


def test_links_respect_who_can_see_each_dataset(client, files):
    load(client, samples.customers_csv(files), name="Customers", visibility="private")
    load(client, samples.orders_xlsx(files), name="Orders", visibility="private")
    assert len(linkage.list_relationships()) >= 1  # the system (and admins) see the link
    from backend import security

    token = security.set_current(security.Principal("someone", frozenset({"ux"}), "ux", "session"))
    try:
        assert linkage.list_relationships() == []
        assert guidance.list_guidance("all") == []
    finally:
        security.reset_current(token)


def test_copies_link_once_and_stale_links_go_after_a_replace(client, files):
    customers = load(client, samples.customers_csv(files), name="Customers")["dataset"]
    orders = load(client, samples.orders_xlsx(files), name="Orders")["dataset"]
    copy = load(client, samples.orders_xlsx(files, "orders_copy.xlsx"), name="Orders copy")["dataset"]
    between = [l for l in _links(client) if {l["a"]["dataset_id"], l["b"]["dataset_id"]} == {orders["id"], copy["id"]}]
    assert between and {l["kind"] for l in between} == {"duplicate"}, between
    assert any(l["kind"] == "foreign_key" and copy["id"] in (l["a"]["dataset_id"], l["b"]["dataset_id"]) for l in _links(client))

    regions = samples.regions_ods(files)
    load(client, regions, mode="replace", dataset_id=copy["id"])
    left = [l for l in _links(client) if copy["id"] in (l["a"]["dataset_id"], l["b"]["dataset_id"]) and customers["id"] in (l["a"]["dataset_id"], l["b"]["dataset_id"])]
    assert left == []
