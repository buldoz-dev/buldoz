"""Deno project providers, the engine's side (19 § The worker, § Allowances;
PP5): the permission flags derived from ``allow`` and the variables the
engine passes, the worker's command and environment, the per-launch worker
directory, the SDK and runtime labels of the lock entry, and the runtime a
``[providers]`` entry resolves to. The worker itself (the Deno host,
buldoz-javascript) runs in the conformance suite (project/test_pp10_deno.py)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from buldoz_engine.config import ConfigError, load_project
from buldoz_engine.project_providers import (
    DENO_HOST_MODULE,
    HOST_VARIABLES,
    WORKER_DIR,
    _deno_sdk_label,
    deno_command,
    deno_flags,
    worker_launch,
)

BASE = {"boundary": "/p/providers/hooks", "code": [], "declaration": "/p/.buldoz/providers/hooks.json",
        "config": "/p/deno.json", "passed": []}
SOCKET = f"{WORKER_DIR}/plugin.sock"
TMP = f"{WORKER_DIR}/tmp"


def _value(flags: list[str], name: str) -> list[str]:
    [found] = [f.split("=", 1)[1].split(",") for f in flags if f.startswith(name + "=")]
    return found


def test_default_flags_deny_everything_but_the_hosts_own_needs():
    flags = deno_flags(**BASE, allow={})
    # the project's deno.lock checked, never written (19 § Import boundary, decided 12-23)
    assert flags[:6] == ["--quiet", "--no-prompt", "--cached-only", "--lock=/p/deno.lock", "--frozen",
                         "--config=/p/deno.json"]
    assert "--no-lock" not in flags
    for flag in ("--deny-run", "--deny-ffi", "--deny-sys"):
        assert flag in flags
    # the host's socket: the only network access, the only path besides the temp dir it may write
    assert _value(flags, "--allow-net") == [f"unix:{SOCKET}"]
    assert _value(flags, "--allow-read") == [SOCKET, TMP, BASE["declaration"], "/p/providers/hooks"]
    assert _value(flags, "--allow-write") == [SOCKET, TMP]
    assert _value(flags, "--allow-env") == [*HOST_VARIABLES, "TMPDIR"]
    assert not [f for f in flags if f.startswith(("--allow-run", "--allow-sys", "--allow-ffi", "--allow-all",
                                                  "--allow-import"))]


def test_declared_allowances_become_flags():
    flags = deno_flags(**{**BASE, "code": ["/p/ops"]}, allow={
        "run": True, "net": ["hooks.internal", "api:443"], "read": ["/p/data"], "write": ["/p/out", TMP],
        "env": ["HOOKS_*"]})
    assert "--allow-run" in flags and "--deny-run" not in flags
    assert f"--allow-net=unix:{SOCKET},hooks.internal,api:443" in flags
    assert _value(flags, "--allow-read") == [SOCKET, TMP, BASE["declaration"], "/p/providers/hooks", "/p/ops",
                                             "/p/data"]
    assert _value(flags, "--allow-write") == [SOCKET, TMP, "/p/out"]  # no duplicate
    assert _value(flags, "--allow-env") == [*HOST_VARIABLES, "TMPDIR", "HOOKS_*"]
    assert "--allow-net" in deno_flags(**BASE, allow={"net": True})
    assert "--deny-run" in deno_flags(**BASE, allow={"run": False})
    assert f"--allow-net=unix:{SOCKET}" in deno_flags(**BASE, allow={"net": []})


def test_a_passed_variable_is_readable_without_allow_env():
    """19 § Allowances (PP5): ``pass_env`` implies ``allow.env`` — the
    variables the engine passes are readable; ``allow.env`` adds the others."""
    flags = deno_flags(**{**BASE, "passed": ["HOOKS_TOKEN", "HOOKS_REGION"]}, allow={"env": ["HOME", "HOOKS_TOKEN"]})
    assert _value(flags, "--allow-env") == [*HOST_VARIABLES, "TMPDIR", "HOOKS_TOKEN", "HOOKS_REGION", "HOME"]


def test_a_comma_is_refused():
    with pytest.raises(ValueError, match="comma"):
        deno_flags(**BASE, allow={"read": ["/p/a,b"]})
    with pytest.raises(ValueError, match="comma"):
        deno_flags(**BASE, allow={"net": ["a,b"]})


def _deno_tree(tmp_path: Path) -> Path:
    (tmp_path / "providers" / "hooks").mkdir(parents=True)
    (tmp_path / "deno.json").write_text(json.dumps({"imports": {DENO_HOST_MODULE: "jsr:@buldoz-dev/buldoz@0.2.0/"
                                                                                  "provider-host"}}), "utf-8")
    deno = tmp_path / "bin" / "deno"
    deno.parent.mkdir()
    deno.write_text("#!/bin/sh\n", "utf-8")
    deno.chmod(0o755)
    return deno


def test_the_worker_command_and_environment(tmp_path, monkeypatch):
    deno = _deno_tree(tmp_path)
    monkeypatch.setenv("BULDOZ_DENO", str(deno))
    monkeypatch.setenv("DENO_DIR", "/cache/deno")
    declaration = tmp_path / ".buldoz" / "providers" / "hooks.json"
    spec = {"project": "providers/hooks", "runtime": "deno", "allow": {"read": ["data"]}}
    command, env = deno_command("hooks", spec, tmp_path, {"HOOKS_TOKEN": "t", "AWS_REGION": "eu"}, declaration)
    assert command[:2] == [str(deno), "run"]
    assert command[-3:] == [DENO_HOST_MODULE, str(declaration), WORKER_DIR]
    assert f"--config={tmp_path / 'deno.json'}" in command
    assert _value(command, "--allow-read")[-2:] == [str(tmp_path / "providers" / "hooks"), str(tmp_path / "data")]
    assert _value(command, "--allow-env") == [*HOST_VARIABLES, "TMPDIR", "AWS_REGION", "HOOKS_TOKEN"]
    assert env == {"HOOKS_TOKEN": "t", "AWS_REGION": "eu", "DENO_DIR": "/cache/deno", "NO_COLOR": "1",
                   "DENO_NO_UPDATE_CHECK": "1", "TMPDIR": TMP}
    with pytest.raises(ConfigError, match="comma"):
        deno_command("hooks", {**spec, "allow": {"write": ["a,b"]}}, tmp_path, {}, declaration)


def test_each_launch_gets_its_own_worker_directory(tmp_path):
    command = ["deno", "run", f"--allow-net=unix:{SOCKET}", DENO_HOST_MODULE, "/d.json", WORKER_DIR]
    first, env = worker_launch(command, {"TMPDIR": TMP, "A": "b"}, str(tmp_path))
    second, _ = worker_launch(command, {"TMPDIR": TMP}, str(tmp_path))
    worker = Path(first[-1])
    assert worker.parent == tmp_path and (worker / "tmp").is_dir() and first[-1] != second[-1]
    assert oct(os.stat(worker).st_mode & 0o777) == "0o700"
    assert first[2] == f"--allow-net=unix:{worker}/plugin.sock"
    assert env == {"TMPDIR": f"{worker}/tmp", "A": "b"}
    # a Python worker's command is left as it is
    python = ["python", "-m", "buldoz_provider.host", "/d.json"]
    assert worker_launch(python, {"A": "b"}, str(tmp_path)) == (python, {"A": "b"})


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
