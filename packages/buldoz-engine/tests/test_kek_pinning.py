"""Store metadata does not choose the KEK (15 § Keys, security review
2026-12-17): a kms: KEK must be the configured one or listed in
buldoz.toml [store] keks; passphrase KEKs authenticate themselves."""

import pytest

from buldoz_engine.config import ConfigError, load_project
from buldoz_engine.crypto import EncryptionError, Keys, PassphraseKek, new_passphrase_kek
from buldoz_store.sqlite import SQLiteStore


class FakeKms:
    """kms:<name>: XOR with a per-key byte; good enough to tell keys apart."""

    def __init__(self):
        self.used: list[str] = []

    def wrap(self, kek, plaintext, context):
        self.used.append(kek)
        return bytes(b ^ len(kek) for b in plaintext)

    unwrap = wrap


@pytest.fixture
def store(tmp_path):
    s = SQLiteStore.init(tmp_path / "state.db")
    yield s
    s.close()


def _keys(store, kms, **kwargs):
    return Keys(store, store.meta()[0]["store_id"], keks={"kms": kms, "passphrase": PassphraseKek("pw-123456")},
                **kwargs)


def test_meta_kek_must_be_pinned(store):
    kms = FakeKms()
    _keys(store, kms, kek="kms:good").init()  # created with the configured KEK
    with pytest.raises(EncryptionError) as exc:
        _keys(store, kms).hmac_key()  # another job, no KEK configured, no pin
    assert exc.value.code == "kek_not_allowed"
    assert _keys(store, kms, allowed_keks=["kms:good"]).hmac_key() is not None


def test_planted_records_and_kek_are_refused(store):
    kms = FakeKms()
    _keys(store, kms, kek="kms:good").init()
    meta, version = store.meta()
    meta["encryption"]["kek"] = "kms:evil"  # new keys would be wrapped under the attacker's key
    for record in meta["hmac_keys"]:
        record.update(kek="kms:evil")  # a data key the attacker knows, wrapped under their key
    store.put_meta(meta, version)
    keys = _keys(store, kms, allowed_keks=["kms:good"])
    for call in (keys.hmac_key, keys.kek, lambda: keys.active_data_key("demo", create=True)):
        with pytest.raises(EncryptionError) as exc:
            call()
        assert exc.value.code == "kek_not_allowed"
    assert "kms:evil" not in kms.used  # never asked to unwrap or wrap with it


def test_passphrase_keks_need_no_pin(store):
    _keys(store, FakeKms(), kek=new_passphrase_kek()).init()
    assert _keys(store, FakeKms()).hmac_key() is not None


def test_store_keks_setting(tmp_path):
    (tmp_path / "buldoz.toml").write_text('[project]\nstack = "demo"\n[store]\nkeks = ["kms:aws.main@alias/x"]\n')
    assert load_project(tmp_path, environ={}).settings()["encryption"] == {"allowed_keks": ["kms:aws.main@alias/x"]}
    (tmp_path / "buldoz.toml").write_text('[project]\nstack = "demo"\n[store]\nkeks = "kms:x"\n')
    with pytest.raises(ConfigError, match="keks"):
        load_project(tmp_path, environ={})
