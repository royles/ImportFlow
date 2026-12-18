"""Background work (linkage after each upload) on a small thread pool inside the app.

Uploads return as soon as the data is stored; fingerprinting and matching follow here. Jobs
for the same dataset are coalesced, so a burst of appends runs linkage once more, not once per
append. Set IMPORTFLOW_SYNC_JOBS=1 to run jobs inline (tests). The work is sampled and
incremental, so a single application process is enough; cdsw.workers are not used.
"""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from backend import db
from backend.settings import env_flag, env_int

log = logging.getLogger("importflow.jobs")
_pool: ThreadPoolExecutor | None = None
_pending: set[tuple[str, str]] = set()
_guard = threading.Lock()


def _executor() -> ThreadPoolExecutor:
    global _pool
    with _guard:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=env_int("JOB_WORKERS", 2, 1, 16), thread_name_prefix="importflow-job")
        return _pool


def _run(job_id: str, kind: str, dataset_id: str) -> None:
    from backend import linkage, security

    with _guard:
        _pending.discard((kind, dataset_id))
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (job_id,))
    # Jobs run as the system, not as whoever triggered them: matching covers every dataset,
    # and what each person is shown is filtered when they read it.
    token = security.set_current(None)
    try:
        if kind == "link":
            linkage.run(dataset_id)
            _publish_manifest(dataset_id)
        status, error = "done", ""
    except Exception as exc:  # a failed match never affects the stored data
        log.exception("Job %s (%s %s) failed", job_id, kind, dataset_id)
        status, error = "failed", str(exc)[:500]
    finally:
        security.reset_current(token)
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET status = ?, error = ?, finished_at = ? WHERE id = ?", (status, error, db.now(), job_id))


def _publish_manifest(dataset_id: str) -> None:
    from backend import contract

    with db.connect() as conn:
        found = conn.execute("SELECT lakehouse_id FROM datasets WHERE id = ?", (dataset_id,)).fetchone()
    if found and found[0]:
        try:
            contract.publish(found[0])
        except Exception as exc:
            log.warning("Could not write the manifest into lakehouse %s: %s", found[0], exc)


def submit(kind: str, dataset_id: str) -> str:
    with _guard:
        if (kind, dataset_id) in _pending:
            return ""
        _pending.add((kind, dataset_id))
    job_id = db.new_id("j")
    with db.connect() as conn:
        conn.execute("INSERT INTO jobs (id, kind, dataset_id, created_at) VALUES (?, ?, ?, ?)", (job_id, kind, dataset_id, db.now()))
    if env_flag("SYNC_JOBS"):
        _run(job_id, kind, dataset_id)
    else:
        _executor().submit(_run, job_id, kind, dataset_id)
    return job_id


def status(dataset_id: str = "") -> list[dict]:
    with db.connect() as conn:
        if dataset_id:
            return db.rows(conn, "SELECT * FROM jobs WHERE dataset_id = ? ORDER BY created_at DESC LIMIT 20", (dataset_id,))
        return db.rows(conn, "SELECT * FROM jobs ORDER BY created_at DESC LIMIT 100")


def rescan_all() -> int:
    """Run linkage again for every dataset (admin), for example after changing thresholds."""
    with db.connect() as conn:
        ids = [r["id"] for r in db.rows(conn, "SELECT id FROM datasets WHERE origin != 'view'")]
    for dataset_id in ids:
        submit("link", dataset_id)
    return len(ids)


def wait(timeout: float = 60.0) -> None:
    """Block until queued jobs finish (tests and shutdown)."""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        with db.connect() as conn:
            busy = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')").fetchone()[0]
        if not busy:
            return
        time.sleep(0.1)
