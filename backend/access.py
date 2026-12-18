"""Who may see and change a dataset.

A dataset has an owner and a visibility (private or public) and may be shared with
named users as viewer or editor. Admins see everything. The same rule is written
once as SQL so the catalog never returns a row the caller may not see, and links,
guidance and collections are shown only when every dataset they touch is visible.
"""

from backend import security
from backend.errors import Forbidden, NotFound

ROLES = ("viewer", "editor")


def visible_sql(alias: str = "d") -> tuple[str, tuple]:
    if security.is_admin():
        return "1 = 1", ()
    user = security.current_user()
    return (
        f"({alias}.owner = ? OR {alias}.visibility = 'public' OR EXISTS "
        f"(SELECT 1 FROM shares s WHERE s.dataset_id = {alias}.id AND s.username = ?))",
        (user, user),
    )


def editable_sql(alias: str = "d") -> tuple[str, tuple]:
    if security.is_admin():
        return "1 = 1", ()
    user = security.current_user()
    return (
        f"({alias}.owner = ? OR EXISTS (SELECT 1 FROM shares s WHERE s.dataset_id = {alias}.id AND s.username = ? AND s.role = 'editor'))",
        (user, user),
    )


def visible_ids(conn) -> set[str]:
    where, params = visible_sql("d")
    return {item[0] for item in conn.execute(f"SELECT d.id FROM datasets d WHERE {where}", params)}


def get_visible(conn, dataset_id: str) -> dict:
    where, params = visible_sql("d")
    found = conn.execute(f"SELECT d.* FROM datasets d WHERE (d.id = ? OR d.slug = ?) AND {where}", (dataset_id, dataset_id, *params)).fetchone()
    if found is None:
        raise NotFound("There is no dataset with that id, or you cannot see it.")
    return dict(found)


def get_editable(conn, dataset_id: str) -> dict:
    dataset = get_visible(conn, dataset_id)
    where, params = editable_sql("d")
    if conn.execute(f"SELECT 1 FROM datasets d WHERE d.id = ? AND {where}", (dataset["id"], *params)).fetchone() is None:
        raise Forbidden("Only the owner, an editor or an admin can change this dataset.")
    return dataset


def is_owner(dataset: dict) -> bool:
    return security.is_admin() or dataset["owner"] == security.current_user()
