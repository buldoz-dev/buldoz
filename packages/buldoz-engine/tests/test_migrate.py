"""`bdz state migrate` (03 § Migrations, correctness review 2026-12-18)."""


import buldoz_engine.migrate as migrate
from buldoz_engine.crypto import Keys, PassphraseKek, SealedStore, new_passphrase_kek
from buldoz_engine.migrate import MigratingStore, migrate_all
from buldoz_store.api import SUPPORTED_STATE_VERSION
from buldoz_store.sqlite import SQLiteStore


def test_the_row_schema_is_the_store_state_version():
    """The first write in a new row schema raises meta.state_version to it:
    the store's `open` must accept what its own engine writes."""
    assert migrate.ROW_SCHEMA == SUPPORTED_STATE_VERSION


def test_full_mode_rows_are_migrated_decrypted_and_written_sealed(tmp_path, monkeypatch):
    store = SQLiteStore.init(tmp_path / "state.db")
    keys = Keys(store, store.meta()[0]["store_id"], keks={"passphrase": PassphraseKek("pw-0123456789")},
                kek=new_passphrase_kek(), mode="full")
    keys.init(mode="full", stacks=["s"])
    sealed = SealedStore(store, keys, keys.store_id)
    sealed.put_resource("s", "a", {"pid": "p1", "status": "live", "row_schema": 1, "observed": {"x": 1}}, None, 0)
    monkeypatch.setattr(migrate, "ROW_SCHEMA", 2)
    monkeypatch.setattr(migrate, "UPGRADES", {1: lambda d: {**d, "upgraded": True}})
    assert migrate_all(MigratingStore(sealed), "s", 0) == 1
    raw = store.get_resource("s", "a").data
    assert set(raw) == {"pid", "status", "$p"}  # nothing in plaintext but what indexing needs
    data = sealed.get_resource("s", "a").data
    assert data["upgraded"] is True and data["row_schema"] == 2 and data["observed"] == {"x": 1}
    store.close()


# The highest state_version the release before S3 delta generations reads
# (`695b0b7`). Store layouts have their own version (04 § S3 layout,
# `layout_version`, ◆ 12-23), so a layout change never raises state_version:
# whatever this engine writes to a new SQLite store, that release still opens
# it. Raise this only together with a row schema change (03 § Migrations).
PREVIOUS_RELEASE_STATE_VERSION = 2


def test_a_new_sqlite_store_still_opens_in_the_previous_release(tmp_path, monkeypatch):
    import buldoz_store.sqlite as store_sqlite

    path = tmp_path / "state.db"
    store = MigratingStore(SQLiteStore.init(path))
    store.put_resource("s", "a", {"pid": "p1", "status": "live"}, None, 0)  # an engine write stamps its schema
    meta = store.meta()[0]
    assert meta["state_version"] <= PREVIOUS_RELEASE_STATE_VERSION
    assert "layout_version" not in meta  # SQLite has one layout
    store.close()
    monkeypatch.setattr(store_sqlite, "SUPPORTED_STATE_VERSION", PREVIOUS_RELEASE_STATE_VERSION)
    again = SQLiteStore.open(path)
    assert again.get_resource("s", "a").data["pid"] == "p1"
    again.close()
