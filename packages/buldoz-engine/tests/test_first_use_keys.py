"""◆ DX audit E2: store keys on first use, and `state init --kek` on a store
that has none yet (13, 15 § Prototype decisions)."""

from __future__ import annotations

import getpass
import io
import sys
from types import SimpleNamespace

import pytest

from buldoz_engine import cli
from buldoz_engine.crypto import EncryptionError
from buldoz_engine.state_cmd import has_store_keys, init_passphrase_keys
from buldoz_store.sqlite import SQLiteStore


class _Project(SimpleNamespace):
    def settings(self) -> dict:
        return {}


def _project(tmp_path, url: str | None = None) -> _Project:
    return _Project(store_url=url or f"sqlite:{tmp_path / 'state.db'}", stack="demo-dev")


def test_keys_are_made_on_a_keyless_store_and_the_clear_dev_key_dropped(tmp_path):
    store = SQLiteStore.init(tmp_path / "s.db")
    assert "dev_hmac_key" in store.meta()[0] and not has_store_keys(store.meta()[0])
    init_passphrase_keys(store, stacks=["demo-dev"], passphrase="first-use-pass")
    meta = store.meta()[0]
    assert has_store_keys(meta) and "dev_hmac_key" not in meta
    assert meta["encryption"]["kek"].startswith("passphrase:argon2id:")
    assert [k["stack"] for k in meta["encryption"]["keys"]] == ["demo-dev"]
    assert [k["status"] for k in meta["hmac_keys"]] == ["active"]
    with pytest.raises(EncryptionError, match="already has store keys"):
        init_passphrase_keys(store, stacks=["demo-dev"], passphrase="first-use-pass")


def test_no_passphrase_no_keys(tmp_path, monkeypatch):
    monkeypatch.delenv("BULDOZ_PASSPHRASE", raising=False)
    monkeypatch.setattr("buldoz_engine.environment._passphrase", [None])
    store = SQLiteStore.init(tmp_path / "s.db")
    with pytest.raises(EncryptionError, match="BULDOZ_PASSPHRASE"):
        init_passphrase_keys(store, stacks=["demo-dev"])
    assert not has_store_keys(store.meta()[0]) and "dev_hmac_key" in store.meta()[0]


def test_an_interrupted_operation_is_recovered_first(tmp_path):
    """The HMAC key changes: an open journal entry is resolved under the key
    it was made with (`bdz recover`), before keys are added."""
    store = SQLiteStore.init(tmp_path / "s.db")
    lease = store.acquire("demo-dev", "", "exclusive", {"run_id": "r1"}, 60.0)
    store.begin_run({"run_id": "r1", "stack": "demo-dev", "kind": "apply", "status": "running"})
    store.append_journal({"run_id": "r1", "seq": 1, "stack": "demo-dev", "address": "a", "op": "create",
                          "status": "intent"}, lease.fence)
    with pytest.raises(EncryptionError, match="bdz recover"):
        init_passphrase_keys(store, stacks=["demo-dev"], passphrase="pass")
    assert not has_store_keys(store.meta()[0])


def _tty(monkeypatch, answers: list[str]) -> None:
    monkeypatch.delenv("BULDOZ_PASSPHRASE", raising=False)
    monkeypatch.setattr("buldoz_engine.environment._passphrase", [None])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": answers.pop(0))


def test_first_plan_on_an_empty_local_store_asks_for_the_passphrase(tmp_path, monkeypatch, capsys):
    project = _project(tmp_path)
    store = SQLiteStore.open(tmp_path / "state.db", auto_init=True)
    _tty(monkeypatch, ["typed-pass", "typed-pass"])
    args = SimpleNamespace()
    assert cli._first_use_keys(project, store, args, cli.Output(False)) is True
    assert args._passphrase == "typed-pass"  # the plan made again unwraps with it
    assert has_store_keys(store.meta()[0])
    assert "Store keys created" in capsys.readouterr().out


def test_first_use_needs_matching_passphrases(tmp_path, monkeypatch):
    store = SQLiteStore.open(tmp_path / "state.db", auto_init=True)
    _tty(monkeypatch, ["one", "two"])
    with pytest.raises(cli.CliError, match="differ"):
        cli._first_use_keys(_project(tmp_path), store, SimpleNamespace(), cli.Output(False))
    assert not has_store_keys(store.meta()[0])


@pytest.mark.parametrize("case", ["rows", "s3", "json", "no_tty"])
def test_no_keys_made_on_first_use_otherwise(tmp_path, monkeypatch, case):
    """Only an empty local store, with a passphrase: a store holding state, a
    shared store, or no way to get a passphrase get the command to run."""
    store = SQLiteStore.open(tmp_path / "state.db", auto_init=True)
    _tty(monkeypatch, ["p", "p"])
    out = cli.Output(case == "json")
    project = _project(tmp_path, "s3://bucket/prefix" if case == "s3" else None)
    if case == "rows":
        lease = store.acquire("other", "", "exclusive", {"run_id": "r1"}, 60.0)
        store.put_resource("other", "a", {"status": "live"}, None, lease.fence)
    if case == "no_tty":
        monkeypatch.setattr(sys, "stdin", io.StringIO())
    assert cli._first_use_keys(project, store, SimpleNamespace(), out) is False
    assert not has_store_keys(store.meta()[0])
    message = cli._keys_needed(project, SimpleNamespace(where="x Password"))
    assert "bdz state init --kek passphrase" in message and "x Password" in message


def test_a_passphrase_store_asks_for_its_passphrase_once(tmp_path, monkeypatch):
    store = SQLiteStore.init(tmp_path / "s.db")
    init_passphrase_keys(store, stacks=["demo-dev"], passphrase="pass")
    asked: list[str] = []
    _tty(monkeypatch, ["pass"])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": asked.append(prompt) or "pass")
    args, settings = SimpleNamespace(), {"encryption": {"allowed_keks": ["kms:x"]}}
    cli._passphrase(store, args, cli.Output(False), settings)
    cli._passphrase(store, args, cli.Output(False), settings)
    assert len(asked) == 1
    assert settings["encryption"] == {"allowed_keks": ["kms:x"], "passphrase": "pass"}
    plain = SQLiteStore.init(tmp_path / "plain.db")  # no passphrase KEK: nothing asked
    cli._passphrase(plain, SimpleNamespace(), cli.Output(False), {})
    assert len(asked) == 1
