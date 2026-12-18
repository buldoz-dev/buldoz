"""Key ids and key deletion (15 § Keys, correctness review 2026-12-18):
ids are never reused while a key with that id is listed, and a key still
used by an export set or a readers entry cannot be deleted."""

from datetime import UTC, datetime, timedelta

import pytest

from buldoz_engine.crypto import EncryptionError, Keys, PassphraseKek, SealedStore, new_passphrase_kek
from buldoz_engine.state_cmd import rekey
from buldoz_store.sqlite import SQLiteStore

LATER = datetime.now(UTC) + timedelta(days=30)  # past the plan max age


@pytest.fixture
def store(tmp_path):
    s = SQLiteStore.init(tmp_path / "state.db")
    yield s
    s.close()


def _keys(store, kek, mode="full"):
    return Keys(store, store.meta()[0]["store_id"], keks={"passphrase": PassphraseKek("pw-0123456789")},
                kek=kek, mode=mode)


def test_rotate_after_delete_never_reuses_a_key_id(store):
    kek = new_passphrase_kek()
    keys = _keys(store, kek)
    keys.init(mode="full", stacks=["s"])
    view = SealedStore(store, keys, keys.store_id)
    view.put_resource("s", "a", {"pid": "p1", "status": "live", "observed": {"x": 1}}, None, 0)
    assert keys.rotate("s") == "s-key-2"
    rekey(keys, view, "s")
    keys.refresh()
    keys.delete("s-key-1", now=LATER)
    assert keys.rotate("s") == "s-key-3"  # not a second s-key-2
    ids = [k["key_id"] for k in store.meta()[0]["encryption"]["keys"]]
    assert sorted(ids) == ["s-key-2", "s-key-3"]

    # a fresh process writes first under the active key, the next one reads it
    writer = _keys(store, kek)
    SealedStore(store, writer, writer.store_id).put_resource(
        "s", "c", {"pid": "p3", "status": "live", "observed": {"pw": "zz"}}, None, 10)
    reader = _keys(store, kek)
    assert SealedStore(store, reader, reader.store_id).get_resource("s", "c").data["observed"] == {"pw": "zz"}


def test_hmac_key_ids_are_not_reused_either(store):
    keys = _keys(store, new_passphrase_kek(), mode="fields")
    keys.init(mode="fields")
    assert keys.rotate() == "hmac-key-2"
    keys.refresh()
    keys.delete("hmac-key-1", now=LATER)
    assert keys.rotate() == "hmac-key-3"


@pytest.mark.parametrize("what", ["exports", "readers"])
def test_a_key_still_sealing_exports_or_readers_is_not_deleted(store, what):
    kek = new_passphrase_kek()
    keys = _keys(store, kek)
    keys.init(mode="full", stacks=["s"])
    view = SealedStore(store, keys, keys.store_id)
    if what == "exports":
        view.put_exports("s", {"url": {"value": "A"}}, None, 0)
    else:
        view.put_readers("s", "consumer", [{"name": "url"}])
    keys.rotate("s")
    keys.refresh()
    with pytest.raises(EncryptionError, match=what) as info:
        keys.delete("s-key-1", now=LATER)
    assert info.value.code == "key_in_use"
    rekey(keys, view, "s")  # re-seals them under s-key-2
    keys.refresh()
    keys.delete("s-key-1", now=LATER)
    fresh = _keys(store, kek)
    sealed = SealedStore(store, fresh, fresh.store_id)
    if what == "exports":
        assert sealed.get_exports("s")[0] == {"url": {"value": "A"}}
    else:
        assert sealed.list_readers("s") == {"consumer": [{"name": "url"}]}
