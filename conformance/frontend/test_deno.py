"""The Deno runtime of synth (06 § Process model, Deno; 12 § A1; 13 [project]).

The engine side, with a stand-in for ``deno`` (``BULDOZ_DENO`` = a script
speaking the protocol over the two pipes and reporting what it was given):
the command line and its sandbox flags, the environment, the channel, a
missing runtime, and ``[project] runtime = "deno"``. Then, when a real Deno
and a buldoz-javascript checkout are at hand (``BULDOZ_JAVASCRIPT``, else a
sibling ``buldoz-javascript`` directory), its programs for the
language-neutral front-end cases run through this engine's real synth host;
skipped otherwise (CI has neither).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

import adapter
from conftest import FIXTURES, ROOT, SPECS, load_json

CASES_DIR = FIXTURES / "frontend-cases"
FAKE_BUNDLE = (SPECS / "fake-registry").resolve()
ROOT_HASH = load_json(FAKE_BUNDLE / "manifest.json")["root"]

FAKE_DENO = '''#!{python}
"""A stand-in for deno: answers like the Deno synth runtime, reporting its argv and environment."""
import hashlib, json, os, struct, sys

def frame(f, message):
    body = json.dumps(message).encode()
    f.write(struct.pack(">I", len(body)) + body)
    f.flush()

def read(f):
    (n,) = struct.unpack(">I", f.read(4))
    return json.loads(f.read(n))

inp = open(os.environ["BULDOZ_SYNTH_IN"], "rb", buffering=0)
out = open(os.environ["BULDOZ_SYNTH_OUT"], "wb", buffering=0)
frame(out, {{"id": 1, "method": "hello", "params": {{"synth_version": "0.1.0", "ir_versions": ["0.1"]}}}})
hello = read(inp)["result"]
frame(out, {{"id": 2, "method": "log", "params": {{"level": "info", "message": json.dumps(
    {{"argv": sys.argv[1:], "env": sorted(os.environ), "cwd": os.getcwd(), "hello": hello}})}}}})
read(inp)
if sys.argv[-1].endswith("fail.ts"):
    frame(out, {{"id": 3, "method": "log", "params": {{"level": "error", "message": "main.ts:1: boom",
        "origin": {{"file": "main.ts", "line": 1}}, "code": "fe.invalid_value"}}}})
    read(inp)
    sys.exit(1)
ir = {{"ir_version": "0.1", "stack": hello["stack"], "program": {{"entry": "main.ts",
      "sources_hash": "sha256:" + "0" * 64, "buldoz": "0.1.0", "runtime": "deno (stand-in)"}},
      "lock_hash": "sha256:" + hashlib.sha256(b"{{}}").hexdigest(), "registries": {{}}, "backends": {{}},
      "resources": []}}
frame(out, {{"id": 3, "method": "emit", "params": {{"ir": ir}}}})
read(inp)
'''


@pytest.fixture
def fake_deno(tmp_path, monkeypatch) -> Path:
    script = tmp_path / "bin" / "deno"
    script.parent.mkdir()
    script.write_text(FAKE_DENO.format(python=sys.executable), "utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("BULDOZ_DENO", str(script))
    return script


def _hello() -> dict:
    return {"stack": "demo", "project": "shop", "backends": {}, "config": {},
            "registries": {"fake": {"root": ROOT_HASH, "path": str(FAKE_BUNDLE)}}}


def _program(tmp_path: Path, name: str = "main.ts") -> Path:
    root = tmp_path / "prog"
    root.mkdir(exist_ok=True)
    (root / name).write_text("// the stand-in does not read it\n", "utf-8")
    return root / name


def test_deno_command_flags_environment_and_channel(tmp_path, fake_deno, monkeypatch):
    monkeypatch.setenv("BULDOZ_PASSPHRASE", "never-passed")
    monkeypatch.setenv("DENO_DIR", str(tmp_path / "deno-cache"))
    entry = _program(tmp_path)
    result = adapter.synth(str(entry), hello=_hello(), answers={}, lock_path=str(tmp_path / "buldoz.lock"),
                           mode="strict")
    assert result["ir"]["program"]["runtime"] == "deno (stand-in)"  # program.python is optional (01)
    report = json.loads(result["logs"][0]["message"])
    argv = report["argv"]
    assert argv[0] == "run" and argv[-3:] == ["--preload", "@buldoz-dev/buldoz/synth", str(entry)]
    for flag in ("--quiet", "--no-prompt", "--cached-only", "--no-lock", "--seed=1", "--deny-net", "--deny-run",
                 "--deny-ffi", "--deny-sys",
                 "--allow-env=BULDOZ_SYNTH_IN,BULDOZ_SYNTH_OUT,BULDOZ_SYNTH_TMP,BULDOZ_SYNTH_TRACEBACK"):
        assert flag in argv, flag
    reads = next(a for a in argv if a.startswith("--allow-read=")).split("=", 1)[1].split(",")
    writes = next(a for a in argv if a.startswith("--allow-write=")).split("=", 1)[1].split(",")
    assert reads[0] == str(entry.parent) and str(FAKE_BUNDLE) in reads
    assert reads[-1].startswith("/dev/fd/") and writes[-1].startswith("/dev/fd/")
    assert reads[1] == writes[0] and Path(writes[0]).name.startswith("buldoz-synth-")  # the synth temp dir
    assert not any(a.startswith(("--allow-net", "--allow-run", "--allow-all", "-A")) for a in argv)
    env = set(report["env"])
    assert {"BULDOZ_SYNTH_IN", "BULDOZ_SYNTH_OUT", "BULDOZ_SYNTH_TMP", "DENO_DIR", "NO_COLOR",
            "DENO_NO_UPDATE_CHECK", "PATH"} <= env
    assert not {"BULDOZ_PASSPHRASE", "BULDOZ_DENO", "PYTHONHASHSEED", "BULDOZ_SYNTH_FD", "HOME"} & env
    assert report["cwd"] == str(entry.parent)
    assert report["hello"]["mode"] == "strict" and report["hello"]["registries"]["fake"]["root"] == ROOT_HASH


def test_deno_program_error_is_reported_with_its_code(tmp_path, fake_deno):
    entry = _program(tmp_path, "fail.ts")
    with pytest.raises(adapter.SynthFailed) as excinfo:
        adapter.synth(str(entry), hello=_hello(), answers={}, lock_path=str(tmp_path / "buldoz.lock"))
    errors = [log for log in excinfo.value.logs if log["level"] == "error"]
    assert errors[-1]["code"] == "fe.invalid_value" and errors[-1]["origin"] == {"file": "main.ts", "line": 1}


def test_missing_deno_is_runtime_not_found(tmp_path, monkeypatch):
    monkeypatch.setenv("BULDOZ_DENO", str(tmp_path / "no-such-deno"))
    with pytest.raises(adapter.SynthFailed) as excinfo:
        adapter.synth(str(_program(tmp_path)), hello=_hello(), answers={}, lock_path=str(tmp_path / "l"))
    assert excinfo.value.code == "RuntimeNotFound" and "BULDOZ_DENO" in str(excinfo.value)


def test_a_path_with_a_comma_is_refused(tmp_path, fake_deno):
    root = tmp_path / "a,b"
    root.mkdir()
    (root / "main.ts").write_text("", "utf-8")
    with pytest.raises(adapter.SynthFailed) as excinfo:
        adapter.synth(str(root / "main.ts"), hello=_hello(), answers={}, lock_path=str(tmp_path / "l"))
    assert excinfo.value.code == "InvalidArgs" and "comma" in str(excinfo.value)


def test_project_runtime_deno(tmp_path):
    from buldoz_engine.config import ConfigError, load_project

    def project(body: str):
        (tmp_path / "buldoz.toml").write_text('[project]\nstack = "dev"\n' + body, "utf-8")
        return load_project(tmp_path, environ={}, search=False)

    assert project('runtime = "deno"\n').entry == tmp_path / "main.ts"  # the default deno entry
    assert project('runtime = "deno"\nentry = "src/app.mjs"\n').runtime == "deno"
    with pytest.raises(ConfigError, match="a deno entry ends in"):
        project('runtime = "deno"\nentry = "main.py"\n')
    with pytest.raises(ConfigError, match="a python entry ends in"):
        project('entry = "main.ts"\n')
    with pytest.raises(ConfigError, match="use python or deno"):
        project('runtime = "node"\n')


# ---------------------------------------------------------------------------- real Deno + buldoz-javascript


def _javascript_repo() -> Path | None:
    candidates = [os.environ.get("BULDOZ_JAVASCRIPT"), ROOT.parent / "buldoz-javascript"]
    for candidate in candidates:
        if candidate and (Path(candidate) / "conformance").is_dir() and (Path(candidate) / "deno.json").is_file():
            return Path(candidate).resolve()
    return None


def _deno() -> str | None:
    return os.environ.get("BULDOZ_DENO") or shutil.which("deno") or next(
        (str(p) for p in [Path.home() / ".deno" / "bin" / "deno"] if p.is_file()), None)


JS_REPO = _javascript_repo()
CASES = sorted(p.name for p in CASES_DIR.iterdir() if (p / "case.json").is_file())


def test_javascript_data_source_runs_in_the_deno_worker(tmp_path, monkeypatch):
    """SY-08 for the Deno runtime (06 § User data sources, Deno form): the
    engine's Deno worker runs the exported function, the result is locked
    (source hash included), strict mode hits, an edit invalidates."""
    deno = _deno()
    if JS_REPO is None or deno is None:
        pytest.skip("needs Deno and a buldoz-javascript checkout (BULDOZ_JAVASCRIPT)")
    monkeypatch.setenv("BULDOZ_DENO", deno)
    root = tmp_path / "prog"
    root.mkdir()
    (root / "deno.json").write_text(json.dumps({"imports": {
        "@buldoz-dev/buldoz": str(JS_REPO / "src" / "mod.ts"),
        "@buldoz-dev/buldoz/synth": str(JS_REPO / "src" / "synth.ts"),
    }}), "utf-8")
    (root / "net.ts").write_text(
        'import * as b from "@buldoz-dev/buldoz";\n\n'
        "export const officeCidrs = b.dataSource(\"officeCidrs\", ({ site }: { site: string }) => {\n"
        '  return ({ paris: ["198.51.100.0/24"] } as Record<string, string[]>)[site];\n'
        "});\n", "utf-8")
    (root / "main.ts").write_text(
        'import * as b from "@buldoz-dev/buldoz";\n'
        'import { officeCidrs } from "./net.ts";\n\n'
        "const { fake } = b.providers;\n"
        'new fake.Provider("main", { region: "eu-west-3", account: "1" });\n'
        'new fake.Tagged("sg", { name: "office", labels: officeCidrs({ site: "paris" }) });\n', "utf-8")
    lock = tmp_path / "buldoz.lock"
    first = adapter.synth(str(root / "main.ts"), hello=_hello(), answers={}, lock_path=str(lock))
    assert first["ir"]["resources"][0]["properties"]["Labels"] == ["198.51.100.0/24"]
    entry = next(iter(load_json(lock)["entries"].values()))
    assert entry["kind"] == "data:net:officeCidrs" and entry["source"]["module"] == "net:officeCidrs"
    adapter.synth(str(root / "main.ts"), hello=_hello(), answers={}, lock_path=str(lock),
                  mode="strict")  # locked: hit, no worker
    module = root / "net.ts"
    module.write_text(module.read_text("utf-8") + "\n// edited\n", "utf-8")
    with pytest.raises(adapter.SynthFailed) as excinfo:  # editing the module invalidates its entry
        adapter.synth(str(root / "main.ts"), hello=_hello(), answers={}, lock_path=str(lock), mode="strict")
    assert excinfo.value.code == "LockMiss"


def test_javascript_unregistered_data_source_is_refused(tmp_path, monkeypatch):
    deno = _deno()
    if JS_REPO is None or deno is None:
        pytest.skip("needs Deno and a buldoz-javascript checkout (BULDOZ_JAVASCRIPT)")
    monkeypatch.setenv("BULDOZ_DENO", deno)
    root = tmp_path / "prog"
    root.mkdir()
    (root / "deno.json").write_text(json.dumps({"imports": {
        "@buldoz-dev/buldoz": str(JS_REPO / "src" / "mod.ts"),
        "@buldoz-dev/buldoz/synth": str(JS_REPO / "src" / "synth.ts"),
    }}), "utf-8")
    # the data RPC is not a way to run any export: the declaration itself must be
    # `export const <name> = …dataSource("<name>", …)` (the engine's static check)
    (root / "net.ts").write_text(
        'import * as b from "@buldoz-dev/buldoz";\n\n'
        'const inner = b.dataSource("anything", (args: Record<string, unknown>) => args);\n'
        "export const anything = inner;\n", "utf-8")
    (root / "main.ts").write_text(
        'import * as b from "@buldoz-dev/buldoz";\n'
        'import { anything } from "./net.ts";\n\n'
        'new b.providers.fake.Provider("main", { region: "eu-west-3", account: "1" });\n'
        'new b.providers.fake.Tagged("sg", { name: "office", tags: anything({}) });\n', "utf-8")
    with pytest.raises(adapter.SynthFailed) as excinfo:
        adapter.synth(str(root / "main.ts"), hello=_hello(), answers={}, lock_path=str(tmp_path / "l"))
    assert excinfo.value.code == "InvalidArgs" and "not a data source" in str(excinfo.value)


@pytest.mark.parametrize("name", CASES)
def test_javascript_program_through_the_engine_host(name, tmp_path, monkeypatch):
    deno = _deno()
    if JS_REPO is None or deno is None:
        pytest.skip("needs Deno and a buldoz-javascript checkout (BULDOZ_JAVASCRIPT)")
    entry = JS_REPO / "conformance" / name / "main.ts"
    if not entry.is_file():
        pytest.skip(f"buldoz-javascript has no program for {name} (its SKIPS say why)")
    monkeypatch.setenv("BULDOZ_DENO", deno)
    case = load_json(CASES_DIR / name / "case.json")
    lock = tmp_path / "buldoz.lock"
    if "lock" in case:
        shutil.copyfile(CASES_DIR / name / case["lock"], lock)
    hello = {"backends": {}, **case["hello"], "registries": {"fake": {"root": ROOT_HASH, "path": str(FAKE_BUNDLE)}}}
    expect = case["expect"]
    runs = []
    for _ in range(case.get("repeat", 1)):
        try:
            result = adapter.synth(str(entry), hello=hello, answers=case.get("answers", {}), lock_path=str(lock),
                                   mode=case["mode"])
        except adapter.SynthFailed as exc:
            assert "error" in expect, (exc.code, exc.data, [log["message"] for log in exc.logs], exc.stderr)
            errors = [log for log in exc.logs if log["level"] == "error"]
            code = (errors[-1].get("code") if errors else None) or exc.code
            assert code == expect["error"]["code"], ([log["message"] for log in errors], exc.stderr)
            if expect["error"].get("origin") == "entry":
                assert errors[-1]["origin"]["file"] == "main.ts"
            return
        assert "ir" in expect, f"expected {expect['error']['code']}, got an IR"
        assert result["ir"]["program"]["runtime"].startswith("deno ")
        semantic = {k: v for k, v in result["ir"].items() if k not in ("program", "diagnostics")}
        semantic["resources"] = [{k: v for k, v in n.items() if k != "origin"} for n in semantic["resources"]]
        assert semantic == load_json(CASES_DIR / name / expect["ir"])
        runs.append(adapter.canonicalize(result["ir"]))
    assert len(set(runs)) == 1
