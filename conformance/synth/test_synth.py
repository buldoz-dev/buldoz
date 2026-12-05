"""SY-01 … SY-10 (07-conformance.md § B) through the real synth subprocess."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

import adapter
from conftest import FIXTURES

PROGRAMS = FIXTURES / "synth"
HELLO = {"stack": "demo", "project": "demo", "backends": {}, "config": {"stage": "dev"}}
ANSWERS = {
    "lookup": [{"kind": "lookup:fake.get_config", "args": {"env": "dev"}, "value": {"size": 3}}],
    "secrets": ["ssm:/demo/db-password"],
}


@pytest.fixture
def program_dir(tmp_path) -> Path:
    """A private copy of the programs (SY-08 edits a module; SY-04 must not write the repo)."""
    dest = tmp_path / "prog"
    shutil.copytree(PROGRAMS, dest, ignore=shutil.ignore_patterns("__pycache__"))
    return dest


def run(program_dir: Path, name: str, *, lock: str = "buldoz.lock", mode: str = "resolve", answers=ANSWERS,
        timeout: float = 30.0):
    return adapter.synth(str(program_dir / name), hello=HELLO, answers=answers,
                         lock_path=str(program_dir / lock), mode=mode, timeout=timeout)


def canonical(ir) -> bytes:
    return adapter.canonicalize(ir)


def test_sy01_same_inputs_same_ir_bytes(program_dir):
    first = run(program_dir, "deterministic.py")
    for _ in range(4):
        again = run(program_dir, "deterministic.py", mode="strict")
        assert canonical(again["ir"]) == canonical(first["ir"])
    assert [r["address"] for r in first["ir"]["resources"]] == sorted(r["address"] for r in first["ir"]["resources"])


def _probe_logs(result) -> dict[str, str]:
    return {m.split(":", 1)[0]: m.split(":", 1)[1].strip() for m in (log["message"] for log in result["logs"])
            if ":" in m}


def test_sy02_sy03_sy04_sandbox(program_dir):
    probes = _probe_logs(run(program_dir, "sandbox_probe.py"))
    assert probes["network"].startswith("refused") and "lookup" in probes["network"]  # SY-02 names the right API
    assert probes["subprocess"].startswith("refused")  # SY-03
    assert probes["os.system"].startswith("refused")
    assert probes["fork"].startswith("refused")
    assert probes["write-outside"].startswith("refused")  # SY-04
    assert probes["write-tmp"] == "allowed"
    assert not (program_dir / "written-by-synth.txt").exists()


def test_sy05_strict_miss_fails_with_origin_and_writes_nothing(program_dir):
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run(program_dir, "lookup.py", mode="strict")
    assert excinfo.value.code == "LockMiss"
    assert excinfo.value.data["origin"] == {"file": "lookup.py", "line": 4}
    assert excinfo.value.resolver_calls == []
    assert not (program_dir / "buldoz.lock").exists()


def test_sy06_resolve_writes_entry_then_strict_hits_without_resolver(program_dir):
    first = run(program_dir, "lookup.py")
    assert first["lock_written"] and [c[0] for c in first["resolver_calls"]] == ["lookup"]
    lock = json.loads((program_dir / "buldoz.lock").read_text())
    assert len(lock["entries"]) == 1
    second = run(program_dir, "lookup.py", mode="strict")
    assert second["resolver_calls"] == []
    assert second["ir"] == first["ir"] and second["lock_hash"] == first["lock_hash"]


def test_sy07_secret_is_a_handle_never_a_value(program_dir):
    result = run(program_dir, "secret.py")
    assert result["ir"]["resources"][0]["properties"]["Password"] == {"$t": "secret", "ref": "ssm:/demo/db-password"}
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run(program_dir, "secret.py", answers={**ANSWERS, "secrets": []})
    assert excinfo.value.code == "LookupFailed"


def test_sy07_sensitive_lookup_refused_unless_secret_ref(program_dir):
    sensitive = {"lookup": [{"kind": "lookup:fake.get_config", "args": {"env": "dev"}, "value": {"size": 3},
                             "sensitive": True}]}
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run(program_dir, "lookup.py", answers=sensitive)
    assert excinfo.value.code == "LookupFailed" and "secret ref" in str(excinfo.value)
    assert not (program_dir / "buldoz.lock").exists()


def test_sy08_data_source_runs_in_worker_and_is_locked(program_dir):
    first = run(program_dir, "datasource.py")
    assert first["ir"]["resources"][0]["properties"]["Cidrs"] == ["198.51.100.0/24"]
    entry = next(iter(json.loads((program_dir / "buldoz.lock").read_text())["entries"].values()))
    assert entry["kind"] == "data:mydata:office_cidrs" and entry["source"]["module"] == "mydata:office_cidrs"
    run(program_dir, "datasource.py", mode="strict")  # locked: hit
    module = program_dir / "mydata.py"
    module.write_text(module.read_text() + "\n# edited\n")
    with pytest.raises(adapter.SynthFailed) as excinfo:  # editing the module invalidates its entry
        run(program_dir, "datasource.py", mode="strict")
    assert excinfo.value.code == "LockMiss"


def test_sy09_exit_without_emit_is_an_error(program_dir):
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run(program_dir, "no_emit.py")
    assert excinfo.value.code == "NoEmit"


def test_sy09_wall_clock_timeout_kills(program_dir):
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run(program_dir, "slow.py", timeout=3)
    assert excinfo.value.code == "Timeout"


def test_invalid_ir_is_refused_with_diagnostics(program_dir):
    with pytest.raises(adapter.SynthFailed) as excinfo:
        run(program_dir, "bad_ir.py")
    assert excinfo.value.code == "InvalidIR"
    assert "ir.schema" in {d["code"] for d in excinfo.value.data}


def test_sy10_lock_hash_covers_only_consumed_entries(program_dir):
    first = run(program_dir, "lookup.py")
    lock_path = program_dir / "buldoz.lock"
    lock = json.loads(lock_path.read_text())
    # add an unrelated, valid entry; key = sha256(JCS([kind, backend, args, source_hash])) (06 § Lock file)
    kind, backend, args = "lookup:fake.unrelated", {"kind": "fake"}, {"x": 1}
    key = "sha256:" + hashlib.sha256(adapter.canonicalize([kind, backend, args, None])).hexdigest()
    lock["entries"][key] = {"kind": kind, "backend": backend, "args": args, "value": {"y": 2},
                            "resolved_at": "2026-12-05T00:00:00Z"}
    lock_path.write_text(json.dumps(lock, indent=2, sort_keys=True))
    second = run(program_dir, "lookup.py", mode="strict")
    assert second["lock_hash"] == first["lock_hash"] == second["ir"]["lock_hash"]
