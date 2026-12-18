"""Test settings: a throwaway data directory, sign-in off unless a test turns it on, jobs run inline."""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

os.environ.setdefault("IMPORTFLOW_DATA_DIR", tempfile.mkdtemp(prefix="importflow-test-"))
os.environ["IMPORTFLOW_AUTH"] = "off"
os.environ["IMPORTFLOW_SYNC_JOBS"] = "1"
os.environ["IMPORTFLOW_SECRET_KEY"] = "test-key-for-importflow-unit-tests-only-0123456789"
os.environ.pop("CDSW_APP_PORT", None)

import pytest  # noqa: E402


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """A fresh, empty ImportFlow for one test."""
    from backend import db, interpret, readcache
    from backend.storage import iceberg

    interpret.reset_pause()
    readcache.clear()
    folder = tmp_path / "data"
    monkeypatch.setenv("IMPORTFLOW_DATA_DIR", str(folder))
    db.reset_cache()
    iceberg._catalogs.clear()
    yield folder
    db.reset_cache()
    iceberg._catalogs.clear()


@pytest.fixture
def client(data_dir):
    from fastapi.testclient import TestClient

    from backend.main import app

    return TestClient(app)


@pytest.fixture
def files(tmp_path):
    folder = tmp_path / "files"
    folder.mkdir()
    return folder


def upload(client, path: Path, options: dict | None = None):
    """Send a file in one request and return the analysed upload."""
    import json

    reply = client.post("/api/uploads/file", files={"file": (path.name, path.read_bytes())}, data={"options": json.dumps(options or {})})
    assert reply.status_code == 201, reply.text
    return reply.json()


def commit(client, upload_id: str, **payload):
    reply = client.post(f"/api/uploads/{upload_id}/commit", json=payload)
    assert reply.status_code == 200, reply.text
    return reply.json()


def load(client, path: Path, **payload):
    """Upload and save a file with the detected settings; returns the commit result."""
    analysed = upload(client, path)
    return commit(client, analysed["id"], name=payload.pop("name", path.stem), **payload)
