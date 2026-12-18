"""Saved secrets are encrypted, bound to their field, never need setup, and are never shown back."""

import os
import stat

import pytest

from backend import secret_store
from backend.errors import BadRequest

KEY = "k" * 40
PLAIN = "sk-pasted-api-key-0123456789"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, data_dir):
    for name in ("IMPORTFLOW_SECRET_KEY", "CDSW_APP_PORT", "CDSW_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    secret_store._warned.clear()


def test_with_a_key_values_are_sealed_and_read_back(monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_SECRET_KEY", KEY)
    sealed = secret_store.seal("s3-secret", "connection:c1:secret_access_key")
    assert sealed.startswith(secret_store.SEALED) and "s3-secret" not in sealed
    assert secret_store.unseal(sealed, "connection:c1:secret_access_key") == "s3-secret"
    assert not (secret_store._key_path()).exists()  # the environment key is used alone


def test_another_key_or_another_field_cannot_read_them(monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_SECRET_KEY", KEY)
    sealed = secret_store.seal("value", "connection:c1:password")
    assert secret_store.unseal(sealed, "connection:c2:password") == ""
    monkeypatch.setenv("IMPORTFLOW_SECRET_KEY", "x" * 40)
    assert secret_store.unseal(sealed, "connection:c1:password") == ""


def test_a_short_key_is_refused(monkeypatch):
    monkeypatch.setenv("IMPORTFLOW_SECRET_KEY", "short")
    with pytest.raises(BadRequest, match="at least 32"):
        secret_store.seal("v", "x")
    assert "at least 32" in secret_store.startup_warning()


@pytest.mark.parametrize("on_cai", [True, False])
def test_with_no_key_set_a_pasted_secret_is_encrypted_with_a_generated_key(monkeypatch, on_cai):
    if on_cai:
        monkeypatch.setenv("CDSW_APP_PORT", "8100")
    sealed = secret_store.seal(PLAIN, "model:m1:api_key")
    assert sealed.startswith(secret_store.SEALED) and PLAIN not in sealed
    path = secret_store._key_path()
    assert path.is_file() and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert secret_store.unseal(sealed, "model:m1:api_key") == PLAIN
    assert secret_store.seal(PLAIN, "model:m1:api_key") != sealed  # fresh nonce each time
    assert secret_store.startup_warning() == ""
    assert secret_store.unseal(sealed, "model:m2:api_key") == ""  # bound to its field


def test_the_key_is_created_once_and_kept(monkeypatch):
    first = secret_store.seal("a", "f")
    key = secret_store._key_path().read_text()
    second = secret_store.seal("b", "f")
    assert secret_store._key_path().read_text() == key
    assert secret_store.unseal(first, "f") == "a" and secret_store.unseal(second, "f") == "b"


def test_adding_a_key_later_keeps_what_was_saved(monkeypatch):
    old = secret_store.seal("saved-before", "f")
    monkeypatch.setenv("IMPORTFLOW_SECRET_KEY", KEY)
    assert secret_store.unseal(old, "f") == "saved-before"
    new = secret_store.seal("saved-after", "f")
    assert secret_store.unseal(new, "f") == "saved-after"
    secret_store._key_path().unlink()  # the environment key alone now reads what was saved with it
    assert secret_store.unseal(new, "f") == "saved-after"
    assert secret_store.unseal(old, "f") == ""  # but not what only the deleted key could read


def test_an_unwritable_data_directory_says_what_to_do(monkeypatch, data_dir):
    from backend.settings import data_dir as get_data_dir

    folder = get_data_dir()
    folder.chmod(0o500)
    try:
        if os.access(folder, os.W_OK):
            pytest.skip("running as a user that ignores directory permissions")
        with pytest.raises(BadRequest, match="IMPORTFLOW_SECRET_KEY"):
            secret_store.seal("v", "x")
    finally:
        folder.chmod(0o700)


def test_values_saved_as_plain_text_are_still_read():
    assert secret_store.unseal("legacy-plain", "f") == "legacy-plain"
