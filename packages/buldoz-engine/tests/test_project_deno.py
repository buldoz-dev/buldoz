"""Deno project providers, the engine's side (19 § The worker, § Allowances;
PP5): the permission flags derived from ``allow``, the channel to the Deno
host (with a stand-in process), the stand-in classes the SDK host calls, the
SDK and runtime labels of the lock entry, and the runtime a ``[providers]``
entry resolves to. The whole worker runs in the conformance suite
(project/test_pp10_deno.py)."""

from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from buldoz_engine import project_deno
from buldoz_engine.config import ConfigError, load_project
from buldoz_engine.project_deno import DenoWorker, WorkerFailure, deno_flags, proxy_class
from buldoz_engine.project_providers import _deno_sdk_label

BASE = {"boundary": "/p/providers/hooks", "code": [], "tmp": "/tmp/bdz-hooks-1", "config": "/p/deno.json",
        "channel_in": "/dev/fd/5", "channel_out": "/dev/fd/8"}


def _value(flags: list[str], name: str) -> list[str]:
    [found] = [f.split("=", 1)[1].split(",") for f in flags if f.startswith(name + "=")]
    return found


def test_default_flags_deny_everything():
    flags = deno_flags(**BASE, allow={})
    assert flags[:5] == ["--quiet", "--no-prompt", "--cached-only", "--no-lock", "--config=/p/deno.json"]
    for flag in ("--deny-net", "--deny-run", "--deny-ffi", "--deny-sys"):
        assert flag in flags
    assert _value(flags, "--allow-read") == ["/p/providers/hooks", "/tmp/bdz-hooks-1", "/dev/fd/5"]
    assert _value(flags, "--allow-write") == ["/tmp/bdz-hooks-1", "/dev/fd/8"]
    assert _value(flags, "--allow-env") == ["BULDOZ_PROVIDER_IN", "BULDOZ_PROVIDER_OUT"]
    assert not [f for f in flags if f.startswith(("--allow-net", "--allow-run", "--allow-sys", "--allow-ffi"))]


def test_declared_allowances_become_flags():
    flags = deno_flags(**{**BASE, "code": ["/p/ops"]}, allow={
        "run": True, "net": ["hooks.internal", "api:443"], "read": ["/p/data"], "write": ["/p/out", "/tmp/bdz-hooks-1"],
        "env": ["HOOKS_*"]})
    assert "--allow-run" in flags and "--deny-run" not in flags
    assert "--allow-net=hooks.internal,api:443" in flags and "--deny-net" not in flags
    assert _value(flags, "--allow-read") == ["/p/providers/hooks", "/p/ops", "/tmp/bdz-hooks-1", "/dev/fd/5", "/p/data"]
    assert _value(flags, "--allow-write") == ["/tmp/bdz-hooks-1", "/dev/fd/8", "/p/out"]  # no duplicate
    assert _value(flags, "--allow-env") == ["BULDOZ_PROVIDER_IN", "BULDOZ_PROVIDER_OUT", "HOOKS_*"]
    assert "--allow-net" in deno_flags(**BASE, allow={"net": True})
    assert "--deny-run" in deno_flags(**BASE, allow={"run": False})
    assert "--deny-net" in deno_flags(**BASE, allow={"net": []})


def test_a_comma_is_refused():
    with pytest.raises(ValueError, match="comma"):
        deno_flags(**BASE, allow={"read": ["/p/a,b"]})
    with pytest.raises(ValueError, match="comma"):
        deno_flags(**BASE, allow={"net": ["a,b"]})


# --------------------------------------------------------------------------- the channel, with a stand-in

STAND_IN = '''#!{python}
import json, os, sys, threading, time
inp = open(os.environ["BULDOZ_PROVIDER_IN"], "rb", buffering=0)
out = open(os.environ["BULDOZ_PROVIDER_OUT"], "wb", buffering=0)
lock = threading.Lock()
print("stand-in stdout line", flush=True)
print("stand-in stderr line", file=sys.stderr, flush=True)

def read(n):
    data = b""
    while len(data) < n:
        chunk = inp.read(n - len(data))
        if not chunk:
            sys.exit(0)
        data += chunk
    return data

def send(message):
    body = json.dumps(message).encode()
    with lock:
        out.write(len(body).to_bytes(4, "big") + body)

def answer(request):
    p = request["params"]
    if request["method"] == "hello":
        return send({{"id": request["id"], "result": {{"entries": {{}}, "types": {{}}, "hello": p}}}})
    action = p["args"][0].get("action") if p["args"] and isinstance(p["args"][0], dict) else None
    if action == "slow":
        time.sleep(0.3)
    if action == "exit":
        os._exit(7)
    if action == "fail":
        return send({{"id": request["id"], "error": {{"class": "Throttled", "code": "TooFast",
                                                    "message": "slow down", "retry_after": 2}}}})
    send({{"id": request["id"], "result": {{"value": {{"echo": p, "token": "t-1234"}}, "secrets": ["token"]}}}})

while True:
    request = json.loads(read(int.from_bytes(read(4), "big")))
    threading.Thread(target=answer, args=(request,)).start()
'''


class Lines:
    def __init__(self):
        self.lines: list[str] = []

    def write(self, text: str) -> None:
        self.lines.append(text)

    def flush(self) -> None:
        pass


@pytest.fixture
def worker(tmp_path):
    script = tmp_path / "deno"
    script.write_text(STAND_IN.format(python=sys.executable), "utf-8")
    script.chmod(0o755)
    (tmp_path / "tmp").mkdir()
    declaration = {"kind": "hooks", "project": str(tmp_path / "hooks"), "code": [], "root": str(tmp_path),
                   "allow": {}, "runtime": "deno", "deno": {"executable": str(script), "config": None}}
    lines = Lines()
    started = DenoWorker(declaration, tmp_path / "tmp", lines)
    started.lines = lines  # type: ignore[attr-defined]
    yield started
    started.stop()


class Ctx:
    phase = "apply"
    config = {"endpoint": "e"}
    deadline = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


def test_channel_calls_errors_and_secrets(worker):
    from buldoz_provider import project

    assert worker.request("hello", {"kind": "hooks"})["hello"] == {"kind": "hooks"}
    value = worker.call("hooks:Hook", "create", [{"action": "x"}], Ctx())
    assert value["echo"] == {"type": "hooks:Hook", "op": "create", "args": [{"action": "x"}],
                             "ctx": {"phase": "apply", "config": {"endpoint": "e"},
                                     "deadline": "2026-12-21T10:00:00+00:00"}}
    assert isinstance(value["token"], project.Secret) and value["token"].value == "t-1234"
    upgraded = worker.call("hooks:Hook", "upgrade", [{"a": 1}, 1], None)
    assert "ctx" not in upgraded["echo"]
    with pytest.raises(project.Error) as excinfo:
        worker.call("hooks:Hook", "create", [{"action": "fail"}], Ctx())
    error = excinfo.value
    assert (error.error_class, error.code, error.message, error.retry_after) == ("Throttled", "TooFast",
                                                                                 "slow down", 2)
    # the process's stdout and stderr become the worker's lines
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and len(worker.lines.lines) < 2:
        time.sleep(0.01)
    assert sorted(worker.lines.lines) == ["stand-in stderr line\n", "stand-in stdout line\n"]


def test_concurrent_calls_are_answered_out_of_order(worker):
    import threading

    order: list[str] = []

    def run(action: str) -> None:
        worker.call("hooks:Hook", "create", [{"action": action}], Ctx())
        order.append(action)

    slow = threading.Thread(target=run, args=("slow",))
    slow.start()
    time.sleep(0.05)
    run("fast")
    slow.join()
    assert order == ["fast", "slow"]


def test_a_dead_process_fails_its_calls(worker):
    with pytest.raises(WorkerFailure) as excinfo:
        worker.request("call", {"type": "hooks:Hook", "op": "create", "args": [{"action": "exit"}]})
    assert excinfo.value.wire["code"] == "WorkerExited" and "exit code 7" in excinfo.value.wire["message"]
    with pytest.raises(WorkerFailure):  # and every later one
        worker.request("call", {"type": "hooks:Hook", "op": "create", "args": [{}]})


def test_proxy_class_forwards_each_declared_operation():
    calls = []

    class Recorder:
        def call(self, type_name, op, args, ctx):
            calls.append((type_name, op, args, ctx))
            return {"ok": op}

    cls = proxy_class(Recorder(), "hooks:Hook", {"ops": ["create", "delete", "upgrade", "bogus"], "schema_version": 3})
    assert cls.__name__ == "Hook" and cls.schema_version == 3
    assert callable(cls.create) and callable(cls.delete) and not hasattr(cls, "read") and not hasattr(cls, "bogus")
    ctx = object()
    assert cls().create({"a": 1}, ctx) == {"ok": "create"}
    cls().delete({"id": "x"}, {"a": 1}, ctx)
    cls().upgrade({"a": 1}, 2)
    assert calls == [("hooks:Hook", "create", [{"a": 1}], ctx), ("hooks:Hook", "delete", [{"id": "x"}, {"a": 1}], ctx),
                     ("hooks:Hook", "upgrade", [{"a": 1}, 2], None)]


def test_main_refuses_a_python_declaration(tmp_path, capsys):
    declaration = tmp_path / "hooks.json"
    declaration.write_text(json.dumps({"kind": "hooks", "project": str(tmp_path)}), "utf-8")
    assert project_deno.main([str(declaration)]) == 2


# --------------------------------------------------------------------------- lock labels and runtime


def _sdk(tmp_path: Path, imports: dict) -> str:
    config = tmp_path / "deno.json"
    config.write_text(json.dumps({"imports": imports}), "utf-8")
    return _deno_sdk_label("hooks", config, {"imports": imports})


def test_sdk_label(tmp_path):
    assert _sdk(tmp_path, {"@buldoz-dev/buldoz": "jsr:@buldoz-dev/buldoz@^0.2.0"}) == "@buldoz-dev/buldoz ^0.2.0"
    assert _sdk(tmp_path, {"@buldoz-dev/buldoz/provider-host": "jsr:@buldoz-dev/buldoz@0.2.1/provider-host"}) \
        == "@buldoz-dev/buldoz 0.2.1"
    package = tmp_path / "vendor" / "buldoz-javascript"
    (package / "src").mkdir(parents=True)
    (package / "deno.json").write_text(json.dumps({"name": "@buldoz-dev/buldoz", "version": "0.3.0"}), "utf-8")
    # a local checkout: its version, never its path (the fingerprint is the same on another machine)
    assert _sdk(tmp_path, {"@buldoz-dev/buldoz/provider-host": "./vendor/buldoz-javascript/src/provider_host.ts"}) \
        == "@buldoz-dev/buldoz 0.3.0"
    with pytest.raises(ConfigError, match="does not map @buldoz-dev/buldoz"):
        _sdk(tmp_path, {"other": "x"})
    with pytest.raises(ConfigError, match="not a checkout"):
        _sdk(tmp_path, {"@buldoz-dev/buldoz/provider-host": "./nowhere/provider_host.ts"})


def _load(tmp_path: Path, providers: str, runtime: str = "python"):
    (tmp_path / "providers" / "hooks").mkdir(parents=True, exist_ok=True)
    entry = "main.ts" if runtime == "deno" else "main.py"
    (tmp_path / "buldoz.toml").write_text(f'[project]\nstack = "dev"\nruntime = "{runtime}"\nentry = "{entry}"\n'
                                          f"[providers]\n{providers}\n", "utf-8")
    return load_project(tmp_path, environ={}, search=False)


def test_the_worker_runtime(tmp_path):
    # default: the program's runtime
    assert _load(tmp_path, 'hooks = { project = "providers/hooks" }').provider_specs["hooks"]["runtime"] == "python"
    assert _load(tmp_path, 'hooks = { project = "providers/hooks" }', "deno").provider_specs["hooks"]["runtime"] == "deno"
    assert _load(tmp_path, 'hooks = { project = "providers/hooks", runtime = "deno" }') \
        .provider_specs["hooks"]["runtime"] == "deno"
    # an SDK built-in runs on Python whatever the program's runtime
    assert _load(tmp_path, 'cmd = { project = "buldoz:command" }', "deno").provider_specs["cmd"]["runtime"] == "python"
    with pytest.raises(ConfigError, match="built-in of the Python provider SDK"):
        _load(tmp_path, 'cmd = { project = "buldoz:command", runtime = "deno" }')
    with pytest.raises(ConfigError, match="use python or deno"):
        _load(tmp_path, 'hooks = { project = "providers/hooks", runtime = "node" }')
