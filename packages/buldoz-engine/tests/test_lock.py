"""Lock file unit checks (06 § Lock file)."""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path

import pytest

from buldoz_core.hashing import digest
from buldoz_engine.lock import LockError, LockFile, SensitiveValue, lock_key

SPECS = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0"
FAKE = {"kind": "fake", "partition": "fake", "account": "000000000001", "region": "eu-west-3"}


def test_packaged_lock_schema_matches_the_spec():
    packaged = resources.files("buldoz_engine").joinpath("schemas/lock.schema.json").read_bytes()
    assert packaged == (SPECS / "lock.schema.json").read_bytes()


def test_spec_example_loads_and_keys_verify():
    lock = LockFile.load(SPECS / "examples" / "buldoz.lock.example.json")
    assert len(lock.entries) == 8
    [fn] = [e for e in lock.entries.values() if e["kind"].startswith("fn:")]  # 20 § Synth-time results
    assert "backend" not in fn and fn["args"] == {"args": ["10.0.0.0/16", 8, 3]}


def test_key_derivation():
    assert lock_key("lookup:fake.x", FAKE, {"a": 1}, None) == digest(["lookup:fake.x", FAKE, {"a": 1}, None])


def test_put_get_hash_and_unused(tmp_path):
    lock = LockFile.load(tmp_path / "buldoz.lock")
    k1 = lock.put("lookup:fake.x", FAKE, {"a": 1}, {"v": 1})
    k2 = lock.put("lookup:fake.y", FAKE, {}, [1, 2])
    assert lock.get(k1)["value"] == {"v": 1}
    assert lock.lock_hash([k1]) == digest({k1: {"v": 1}})
    assert lock.unused([k1]) == [k2]


def test_resolved_at_does_not_change_lock_hash(tmp_path):
    lock = LockFile.load(tmp_path / "buldoz.lock")
    key = lock.put("lookup:fake.x", FAKE, {"a": 1}, {"v": 1})
    before = lock.lock_hash([key])
    lock.entries[key]["resolved_at"] = "2030-01-01T00:00:00Z"
    assert lock.lock_hash([key]) == before


def test_save_is_deterministic_and_only_when_changed(tmp_path):
    path = tmp_path / "buldoz.lock"
    lock = LockFile.load(path)
    lock.put("lookup:fake.y", FAKE, {}, 1)
    lock.put("lookup:fake.x", FAKE, {}, 2)
    assert lock.save() is True
    text = path.read_text()
    assert text.endswith("\n") and json.loads(text) == lock.data
    assert lock.save() is False  # unchanged
    reloaded = LockFile.load(path)
    assert reloaded.dumps() == text


def test_sensitive_plaintext_refused_secret_ref_accepted(tmp_path):
    lock = LockFile.load(tmp_path / "buldoz.lock")
    with pytest.raises(SensitiveValue):
        lock.put("lookup:fake.pw", FAKE, {}, "hunter2", sensitive=True)
    lock.put("lookup:fake.pw", FAKE, {}, {"$t": "secret", "ref": "ssm:/x"}, sensitive=True)


def test_tampered_entry_key_is_refused(tmp_path):
    path = tmp_path / "buldoz.lock"
    lock = LockFile.load(path)
    lock.put("lookup:fake.x", FAKE, {"a": 1}, 1)
    lock.save()
    data = json.loads(path.read_text())
    entry = next(iter(data["entries"].values()))
    entry["args"] = {"a": 2}
    path.write_text(json.dumps(data))
    with pytest.raises(LockError, match="does not match"):
        LockFile.load(path)


def test_credentials_in_backend_identity_refused(tmp_path):
    lock = LockFile.load(tmp_path / "buldoz.lock")
    with pytest.raises(LockError):
        lock.put("lookup:fake.x", {**FAKE, "secret_key": "AKIA"}, {}, 1)


def test_save_never_leaves_a_truncated_lock_file(tmp_path, monkeypatch):
    """A failure while writing (here: a value that cannot be encoded; a crash
    or a full disk alike) leaves the previous file whole (write, fsync,
    rename)."""
    path = tmp_path / "buldoz.lock"
    lock = LockFile.load(SPECS / "examples" / "buldoz.lock.example.json")
    assert lock.save(path)
    before = path.read_bytes()
    lock.changed = True
    monkeypatch.setattr(LockFile, "dumps", lambda self: '{"broken": "\ud800"}\n')
    with pytest.raises(UnicodeEncodeError):
        lock.save()
    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["buldoz.lock"]  # no temporary file left


def test_project_provider_pin_round_trips(tmp_path):
    """19 § Fingerprint and lock: the project shape, ``deps: null`` and
    ``code_dirs: []`` included, validates and persists."""
    pin = {"project": "providers/hooks", "code_dirs": [], "runtime": "python 3.13.1",
           "sdk": "buldoz-provider 0.1.0", "code": f"sha256:{'a' * 64}", "deps": None,
           "fingerprint": f"sha256:{'b' * 64}"}
    lock = LockFile.load(tmp_path / "buldoz.lock")
    lock.pin_provider("hooks", pin)
    lock.save()
    assert LockFile.load(tmp_path / "buldoz.lock").provider_pin("hooks") == pin


def test_project_provider_pin_requires_the_whole_shape(tmp_path):
    lock = LockFile.load(tmp_path / "buldoz.lock")
    with pytest.raises(KeyError):
        lock.pin_provider("hooks", {"project": "providers/hooks"})
    bad = {"project": "providers/hooks", "code_dirs": [], "runtime": "python 3.13.1",
           "sdk": "buldoz-provider 0.1.0", "code": "not-a-hash", "deps": None,
           "fingerprint": f"sha256:{'b' * 64}"}
    with pytest.raises(LockError):
        lock.pin_provider("hooks", bad)
