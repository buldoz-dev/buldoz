"""Commands another package serves (``PLUGIN_COMMANDS``, tf-convert § CLI):
``bdz convert`` runs ``buldoz-convert``'s ``buldoz.commands`` entry point
with the arguments after the command, or says how to get the package; the
``--help`` path never looks the entry point up (13 § budget)."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest

from buldoz_engine import cli


class _EntryPoint:
    def __init__(self, func: Any):
        self.func = func

    def load(self) -> Any:
        return self.func


@pytest.fixture
def served(monkeypatch):
    calls: list[tuple[list[str], str]] = []

    def command(argv: list[str], prog: str) -> int:
        calls.append((argv, prog))
        return 3

    def entry_points(*, group: str, name: str) -> list[_EntryPoint]:
        assert group == "buldoz.commands"
        return [_EntryPoint(command)] if name == "convert" else []

    monkeypatch.setattr("importlib.metadata.entry_points", entry_points)
    return calls


@pytest.fixture
def absent(monkeypatch):
    monkeypatch.setattr("importlib.metadata.entry_points", lambda **_: [])


def test_arguments_after_the_command_are_the_package_s(served):
    argv = ["infra", "--dry-run", "--env", "prod=prod.tfvars", "-s", "x", "-h", "--json"]
    assert cli.main(["convert", *argv], "bdz") == 3
    assert served == [(argv, "bdz convert")]


def test_json_before_the_command_is_passed_on(served):
    assert cli.main(["--json", "convert", "infra"], "bdz") == 3
    assert served == [(["--json", "infra"], "bdz convert")]


def test_install_hint_when_the_package_is_absent(absent, capsys):
    assert cli.main(["convert", "infra", "--dry-run"], "bdz") == cli.EXIT_ERROR
    err = capsys.readouterr().err
    assert "bdz convert is served by the buldoz-convert package" in err


def test_install_hint_as_json_events(absent, capsys):
    assert cli.main(["--json", "convert"], "bdz") == cli.EXIT_ERROR
    error, last = (json.loads(line) for line in capsys.readouterr().out.splitlines())
    assert error["event"] == "error" and "buldoz-convert" in error["message"]
    assert last == {"code": cli.EXIT_ERROR, "event": "exit"}


def test_help_lists_the_command_without_looking_it_up():
    code = ("import sys, contextlib, io, buldoz_engine.cli as c\n"
            "with contextlib.redirect_stdout(io.StringIO()) as out:\n"
            "    try: c.main(['--help'], 'bdz')\n"
            "    except SystemExit: pass\n"
            "print('convert' in out.getvalue(), 'importlib.metadata' in sys.modules)")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.split() == ["True", "False"]
