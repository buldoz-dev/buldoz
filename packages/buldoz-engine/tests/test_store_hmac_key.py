"""Stores without store keys HMAC with their own random key (15 § Prototype
decisions, security review 2026-12-17), never with a public constant."""

from buldoz_engine.crypto import LEGACY_HMAC, dev_hmac_key
from buldoz_engine.run import _run_hmac_key
from buldoz_store.api import ReadOnlyStore
from buldoz_store.sqlite import SQLiteStore


def _legacy(path):
    """A keyless store as made before meta.dev_hmac_key existed."""
    store = SQLiteStore.init(path)
    meta, version = store.meta()
    meta.pop("dev_hmac_key")
    store.put_meta(meta, version)
    return store


def test_every_new_store_has_its_own_key(tmp_path):
    a, b = SQLiteStore.init(tmp_path / "a.db"), SQLiteStore.init(tmp_path / "b.db")
    ka, kb = dev_hmac_key(a, create=False), dev_hmac_key(b, create=False)
    assert ka and kb and ka[1] != kb[1] and len(ka[1]) == 32 and ka[1] != LEGACY_HMAC[1]
    assert _run_hmac_key({}, None, False, store=a) == ka
    assert _run_hmac_key({}, None, False, store=ReadOnlyStore(a), plan_only=True) == ka


def test_an_older_store_gets_one_at_its_first_writing_run(tmp_path):
    store = _legacy(tmp_path / "old.db")
    # a plan writes nothing: it compares with the key the rows were made with
    assert _run_hmac_key({}, None, False, store=ReadOnlyStore(store), plan_only=True) == LEGACY_HMAC
    assert _run_hmac_key({}, None, False, store=store, create_dev=False) == LEGACY_HMAC  # an applied plan file
    created = _run_hmac_key({}, None, False, store=store)
    assert created != LEGACY_HMAC and dev_hmac_key(store, create=False) == created
    assert _run_hmac_key({}, None, False, store=store) == created  # stable


def test_explicit_test_key_still_wins(tmp_path):
    store = SQLiteStore.init(tmp_path / "s.db")
    assert _run_hmac_key({"hmac_key": "k", "hmac_key_id": "t"}, None, False, store=store) == ("t", b"k")
