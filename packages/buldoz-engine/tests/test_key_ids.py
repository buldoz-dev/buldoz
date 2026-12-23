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


def _old_run(view, stack="s", run_id="01J0000000000000000000OLDR"):
    """A run started before any rotation of the test, still running, with an
    open entry (how `keys delete` finds running runs)."""
    view.begin_run({"run_id": run_id, "stack": stack, "kind": "apply", "status": "running",
                    "started_at": "2026-01-01T00:00:00Z"})  # execute._iso: no fractions
    view.append_journal({"run_id": run_id, "seq": 1, "stack": stack, "address": "a", "op": "create"}, 0)


@pytest.mark.parametrize("mode", ["fields", "full"])
def test_a_key_retired_while_a_run_was_running_is_not_deleted(store, mode):
    keys = _keys(store, new_passphrase_kek(), mode=mode)
    keys.init(mode=mode, stacks=["s"])
    view = SealedStore(store, keys, keys.store_id) if mode == "full" else store
    _old_run(view)
    keys.rotate()  # the HMAC key: nothing references hmac-key-1
    keys.refresh()
    with pytest.raises(EncryptionError, match="still running") as info:
        keys.delete("hmac-key-1", now=LATER)
    assert info.value.code == "key_in_use"


def test_full_mode_hmac_references_inside_sealed_rows_count(store):
    keys = _keys(store, new_passphrase_kek())
    keys.init(mode="full", stacks=["s"])
    view = SealedStore(store, keys, keys.store_id)
    hk, h = keys.hmac("a password")
    view.put_resource("s", "a", {"pid": "p1", "status": "live",
                                 "applied_inputs": {"Password": {"$t": "hmac", "k": hk, "v": h}}}, None, 0)
    keys.rotate()
    keys.refresh()
    with pytest.raises(EncryptionError, match="s/a") as info:
        keys.delete(hk, now=LATER)
    assert info.value.code == "key_in_use"


@pytest.mark.parametrize("which", ["data", "hmac"])
def test_a_key_made_while_another_writer_made_it_too_is_the_winners(store, which):
    """15 § Keys: two runs creating a stack's first key at once (the CAS loop
    on meta loses once) both use the key meta keeps — never the one the loser
    made and could not store (found by SC-02's two concurrent first
    encryptions: a field sealed under a key no one could unwrap)."""
    from buldoz_store.api import Conflict

    kek = new_passphrase_kek()
    winner, loser = _keys(store, kek, mode="fields"), _keys(store, kek, mode="fields")

    class Racing:
        """The loser's store: its first meta write finds the winner's key stored."""

        lost = False

        def __getattr__(self, name):
            return getattr(store, name)

        def put_meta(self, meta, version):
            if not Racing.lost:
                Racing.lost = True
                (winner.active_data_key("s") if which == "data" else winner.hmac_key())
                raise Conflict("meta changed")
            return store.put_meta(meta, version)

    loser.store = Racing()
    if which == "data":
        assert loser.active_data_key("s") == winner.active_data_key("s")
        field = loser.encrypt("s", ["aad"], "value")
        assert winner.decrypt("s", ["aad"], field) == "value"
    else:
        assert loser.hmac_key() == winner.hmac_key()
    assert Racing.lost
