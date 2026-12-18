"""`mode: full` refuses plaintext the engine would act on (15 § Whole-state
encryption, security review 2026-12-17): only stacks that held plaintext
before the mode came into force are read as they are, until rekeyed."""

import pytest

from buldoz_engine.crypto import EncryptionError, Keys, PassphraseKek, SealedStore, new_passphrase_kek
from buldoz_engine.migrate import MigratingStore
from buldoz_engine.state_cmd import rekey
from buldoz_store.sqlite import SQLiteStore

ROW = {"pid": "p-1", "status": "live", "type": "fake:Thing", "observed": {"Name": "x"}}


@pytest.fixture
def store(tmp_path):
    s = SQLiteStore.init(tmp_path / "state.db")
    yield s
    s.close()


def _full(store) -> Keys:
    keys = Keys(store, store.meta()[0]["store_id"], keks={"passphrase": PassphraseKek("pw-0123456789")},
                kek=new_passphrase_kek(), mode="full")
    keys.init(mode="full")
    return keys


def _plant(store, stack, address="planted", fence=0):
    """What someone with write access to the store could do: a plaintext row."""
    store.put_resource(stack, address, dict(ROW), None, fence)


def test_plaintext_row_in_a_full_store_is_refused(store):
    keys = _full(store)
    assert keys.plaintext_stacks() == frozenset()
    sealed = SealedStore(store, keys, keys.store_id)
    sealed.put_resource("demo", "real", dict(ROW), None, 0)
    assert sealed.get_resource("demo", "real").data["type"] == "fake:Thing"
    _plant(store, "demo")
    with pytest.raises(EncryptionError, match="plaintext") as exc:
        sealed.get_resource("demo", "planted")
    assert exc.value.code == "corrupt"
    with pytest.raises(EncryptionError):
        sealed.list_resources("demo")
    store.put_exports("demo", {"vpc_id": {"value": "planted"}}, None, 0)
    with pytest.raises(EncryptionError, match="export set"):
        sealed.get_exports("demo")


def test_stacks_with_older_plaintext_are_read_until_rekeyed(store):
    _plant(store, "old", "a")  # written before full mode
    keys = _full(store)
    assert keys.plaintext_stacks() == frozenset({"old"})
    view = MigratingStore(SealedStore(store, keys, keys.store_id))
    assert view.get_resource("old", "a").data["pid"] == "p-1"
    assert rekey(keys, view, "old") == 1
    keys.refresh()
    assert keys.plaintext_stacks() == frozenset()
    assert "$p" in store.get_resource("old", "a").data  # sealed now
    _plant(store, "old", "b", fence=99)
    with pytest.raises(EncryptionError, match="plaintext"):
        SealedStore(store, keys, keys.store_id).get_resource("old", "b")
