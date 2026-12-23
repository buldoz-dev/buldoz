"""Language-neutral front-end cases (07 § B′, 12 § A8): the fixtures every
front-end passes, canonical here, copied by the language repositories.

``conformance/fixtures/frontend-cases/<case>/`` holds ``case.json`` (the
scenario: what the program declares, in prose; the ``hello`` the engine
sends; the engine's answers; the expected outcome), ``expected.ir.json`` (the
IR without ``program``, ``diagnostics`` and origins — nodes' and ``fn``
call sites') or an expected error code, and optionally ``lock.json`` (a lock
file answering lookups). Each front-end repository holds one program per
case in its language and a runner comparing its synth to the expectation.
``registries`` lists the bundles the case's ``hello`` carries: the fake
bundle, the engine's built-in ``buldoz`` functions bundle for cases
calling ``buldoz.fn.*`` (20), and ``cmd`` for ``bdz.Command`` cases (19 §
bdz.Command): ``_registries/cmd``, the bundle of the provider SDK's
``buldoz:command`` built-in compiled as namespace ``cmd``, which ``hello``
marks ``{"project": true, "builtin": "command", "code": []}`` (``HELLO_MARKS``:
every front-end's runner adds the same marks).

Here: every fixture is well formed and its expected IR passes the engine's
validation (shape + graph); then the pinned buldoz-python checkout's Python
programs (``conformance/frontend/<case>/main.py``) run through this engine's
real synth host — sandbox, emit validation, lock/known/stack-read
cross-checks — and must give the expected outcome.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

import adapter
import buldoz_core
from buldoz_engine.functions import builtin_hello
from conftest import FIXTURES, SPECS, load_json

CASES_DIR = FIXTURES / "frontend-cases"
CASES = sorted(p.name for p in CASES_DIR.iterdir() if (p / "case.json").is_file())
FAKE_BUNDLE = (SPECS / "fake-registry").resolve()
COMMAND_BUNDLE = (CASES_DIR / "_registries" / "cmd").resolve()
BUNDLES = {"fake": FAKE_BUNDLE, "buldoz": Path(builtin_hello()["path"]), "cmd": COMMAND_BUNDLE}
# what hello says of a case's registry besides its root and path (06 § Methods, 19)
HELLO_MARKS = {"cmd": {"project": True, "builtin": "command", "code": []}}
CASE_KEYS = {"covers", "summary", "program", "hello", "registries", "mode", "answers", "lock", "repeat", "expect"}
ERROR_CODES = {"LockMiss", "LookupFailed", "InvalidIR", "NoEmit"}  # 06 codes a case may expect besides fe.*


def _python_repo() -> Path | None:
    repo = Path(buldoz_core.__file__).resolve().parents[4]
    return repo if (repo / "vendor" / "SOURCES.json").is_file() else None


PYTHON_REPO = _python_repo()


def semantic(ir: dict) -> dict:
    """The IR as a case states it: no ``program``, ``diagnostics`` or origins
    (nodes', and the call sites of ``fn`` values: 20)."""
    out = {k: v for k, v in ir.items() if k not in ("program", "diagnostics")}
    out["resources"] = [{k: v for k, v in n.items() if k != "origin"} for n in ir.get("resources", [])]
    return strip_call_origins(out)


def strip_call_origins(value):
    if isinstance(value, dict):
        if value.get("$t") == "lit":
            return value
        return {k: strip_call_origins(v) for k, v in value.items() if not (k == "origin" and value.get("$t") == "fn")}
    if isinstance(value, list):
        return [strip_call_origins(v) for v in value]
    return value


def hello_registries(case: dict) -> dict:
    """``hello.registries`` of a case: the bundles it lists (11, 20)."""
    return {ns: {"root": load_json(BUNDLES[ns] / "manifest.json")["root"], "path": str(BUNDLES[ns]),
                 **HELLO_MARKS.get(ns, {})}
            for ns in case["registries"]}


def test_cases_exist():
    assert len(CASES) >= 60


@pytest.mark.parametrize("name", CASES)
def test_case_is_well_formed(name):
    case = load_json(CASES_DIR / name / "case.json")
    assert set(case) <= CASE_KEYS, set(case) - CASE_KEYS
    assert case["covers"] and case["summary"] and case["program"]
    assert set(case["hello"]) <= {"stack", "project", "config", "previous_stacks"}
    assert case["registries"] in (["fake"], ["buldoz", "fake"], ["cmd"])
    assert case["mode"] in ("strict", "resolve")
    assert set(case.get("answers", {})) <= {"known", "stack_read", "lookup", "inventory", "secrets"}
    if "lock" in case:
        lock = load_json(CASES_DIR / name / case["lock"])
        assert lock["lock_version"] == 1 and lock["entries"]
    expect = case["expect"]
    assert len(expect) == 1 and set(expect) <= {"ir", "error"}
    if "error" in expect:
        code = expect["error"]["code"]
        assert code.startswith("fe.") or code in ERROR_CODES, code
        assert set(expect["error"]) <= {"code", "origin"} and expect["error"].get("origin", "entry") == "entry"
    else:
        assert (CASES_DIR / name / expect["ir"]).is_file()


@pytest.mark.parametrize("name", [n for n in CASES if "ir" in load_json(CASES_DIR / n / "case.json")["expect"]])
def test_expected_ir_is_valid(name):
    """The expected IR, with a placeholder ``program`` and origins put back,
    passes shape and graph validation (01)."""
    ir = copy.deepcopy(load_json(CASES_DIR / name / "expected.ir.json"))
    ir["program"] = {"entry": "main", "sources_hash": "sha256:" + "0" * 64, "buldoz": "0", "python": "0"}
    for node in ir["resources"]:
        node["origin"] = {"file": "main", "line": 1}
    assert adapter.validate_ir(ir) == []
    case = load_json(CASES_DIR / name / "case.json")
    roots = {ns: spec["root"] for ns, spec in hello_registries(case).items()}
    assert ir["registries"] and set(ir["registries"]) <= set(roots)
    assert all(ir["registries"][ns] == roots[ns] for ns in ir["registries"])


@pytest.mark.parametrize("name", CASES)
def test_python_program_through_the_engine_host(name, tmp_path):
    program = PYTHON_REPO / "conformance" / "frontend" / name if PYTHON_REPO else None
    if program is None or not (program / "main.py").is_file():
        pytest.skip(f"no Python program for {name} in the buldoz-python checkout")
    case = load_json(CASES_DIR / name / "case.json")
    work = tmp_path / "prog"
    shutil.copytree(program, work, ignore=shutil.ignore_patterns("__pycache__"))
    lock = tmp_path / "buldoz.lock"
    if "lock" in case:
        shutil.copyfile(CASES_DIR / name / case["lock"], lock)
    hello = {"backends": {}, **case["hello"], "registries": hello_registries(case)}
    expect = case["expect"]
    runs = []
    for _ in range(case.get("repeat", 1)):
        try:
            result = adapter.synth(str(work / "main.py"), hello=hello, answers=case.get("answers", {}),
                                   lock_path=str(lock), mode=case["mode"])
        except adapter.SynthFailed as exc:
            assert "error" in expect, (exc.code, exc.data, [log["message"] for log in exc.logs])
            errors = [log for log in exc.logs if log["level"] == "error"]
            code = (errors[-1].get("code") if errors else None) or exc.code
            assert code == expect["error"]["code"], [log["message"] for log in errors]
            if expect["error"].get("origin") == "entry":
                assert errors[-1]["origin"]["file"] == "main.py"
            return
        assert "ir" in expect, f"expected {expect['error']['code']}, got an IR"
        text = json.dumps(result["ir"], ensure_ascii=False)
        assert str(work) not in text and str(work.resolve()) not in text  # no absolute path in the IR (01)
        assert ".tftpl" not in text  # FN-08: templatefile's path stays in synth, its text is the argument
        runs.append(adapter.canonicalize(result["ir"]))
        assert semantic(result["ir"]) == load_json(CASES_DIR / name / expect["ir"])
    assert len(set(runs)) == 1  # repeat: byte-identical (SY-01)


def test_the_command_bundle_is_the_sdks_builtin():
    """``_registries/cmd`` is what the pinned provider SDK compiles for
    ``buldoz:command`` (namespace ``cmd``): regenerate it when that changes
    (``write_bundle(…, ns="cmd", version="sha256:" + "0" * 64, …)``)."""
    from buldoz_core.registry import Bundle

    pytest.importorskip("buldoz_provider")
    from buldoz_provider.builtins import builtin
    from buldoz_provider.host import collect_types
    from buldoz_provider.project import compile_entries

    entries = compile_entries(collect_types(builtin("buldoz:command").load()), "cmd")
    bundle = Bundle.open(COMMAND_BUNDLE)
    assert {t: dict(bundle.entry(t)) for t in bundle.index if "::" not in t} == entries


def test_case_json_is_deterministic_pretty_json():
    """Fixtures are written like the lock file (sorted keys, 2-space indent,
    trailing newline) so every language reads and diffs them the same way."""
    for name in CASES:
        for path in (CASES_DIR / name).glob("*.json"):
            text = path.read_text("utf-8")
            assert text == json.dumps(json.loads(text), indent=2, sort_keys=True, ensure_ascii=False) + "\n", path


def test_fn_templatefile_case_carries_the_file_text():
    """FN-08 seen from the fixtures: the call's first argument is the file's
    text byte for byte (its CR LF kept), the vars one object; no path."""
    expected = load_json(CASES_DIR / "fn-templatefile" / "expected.ir.json")
    [web] = [n for n in expected["resources"] if n["address"] == "web"]
    call = web["properties"]["Target"]
    assert call["fn"] == "buldoz::templatefile@1"
    assert call["args"][0] == "port=${port}\n%{ for n in names ~}\nhost ${n}\n%{ endfor ~}\nbucket=${bucket}\r\n"
    assert call["args"][1] == {"bucket": {"$t": "ref", "address": "b", "path": ["Value"]}, "names": ["a", "b"],
                               "port": 8080}
    assert "tftpl" not in json.dumps(expected)


def test_fn_inspect_case_consumes_the_inspected_calls_only():
    """FN-06 seen from the fixtures: of the three ``fn:`` entries of
    `fn-inspect`'s lock file, the two calls the program inspects count in
    lock_hash; the lazy call's entry does not."""
    from buldoz_core.hashing import digest

    lock = load_json(CASES_DIR / "fn-inspect" / "lock.json")
    expected = load_json(CASES_DIR / "fn-inspect" / "expected.ir.json")
    consumed = {k: e["value"] for k, e in lock["entries"].items() if e["args"]["args"][-1] != 6}
    assert expected["lock_hash"] == digest(consumed) and len(consumed) == 2
    assert all(e["kind"].startswith("fn:") and "backend" not in e for e in lock["entries"].values())
