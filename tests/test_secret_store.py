"""Connection secrets are encrypted with IMPORTFLOW_SECRET_KEY, bound to their field, and refused on Cloudera AI without it."""

import os

import pytest

from backend import secret_store
from backend.errors import BadRequest

KEY = "k" * 40


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("IMPORTFLOW_SECRET_KEY", "IMPORTFLOW_ALLOW_PLAINTEXT_SECRETS", "CDSW_APP_PORT", "CDSW_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    secret_store._warned.clear()


def test_with_a_key_values_are_sealed_and_read_back(monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_SECRET_KEY", KEY)
    sealed = secret_store.seal("s3-secret", "connection:c1:secret_access_key")
    assert sealed.startswith(secret_store.SEALED) and "s3-secret" not in sealed
    assert secret_store.unseal(sealed, "connection:c1:secret_access_key") == "s3-secret"


def test_another_key_or_another_field_cannot_read_them(monkeypatch, caplog):
    monkeypatch.setenv("IMPORTFLOW_SECRET_KEY", KEY)
    sealed = secret_store.seal("value", "connection:c1:password")
    assert secret_store.unseal(sealed, "connection:c2:password") == ""
    monkeypatch.setenv("IMPORTFLOW_SECRET_KEY", "x" * 40)
    assert secret_store.unseal(sealed, "connection:c1:password") == ""


def test_a_short_key_is_refused(monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_SECRET_KEY", "short")
    with pytest.raises(BadRequest, match="at least 32"):
        secret_store.seal("v", "x")


def test_on_cloudera_ai_without_a_key_secrets_are_refused_unless_allowed(monkeypatch):
    monkeypatch.setenv("CDSW_APP_PORT", "8100")
    with pytest.raises(BadRequest, match="IMPORTFLOW_SECRET_KEY"):
        secret_store.seal("v", "x")
    assert "IMPORTFLOW_SECRET_KEY" in secret_store.startup_warning()
    monkeypatch.setenv("IMPORTFLOW_ALLOW_PLAINTEXT_SECRETS", "1")
    assert secret_store.seal("v", "x") == "v"


def test_local_development_without_a_key_keeps_plain_text():
    assert secret_store.seal("v", "x") == "v"
    assert secret_store.startup_warning() == ""
