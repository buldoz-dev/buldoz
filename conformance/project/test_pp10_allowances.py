"""PP-10 (19 § Conformance), Python half: allowances.

Deny-all by default (19 § Decisions 2): the Python guard refuses
``subprocess`` without ``allow.run``, sockets without ``allow.net`` and
writes outside the worker's temp dir without ``allow.write``, each with a
message naming the ``allow`` key — the apply fails ``Fatal`` and nothing is
recorded; the worker's own temp dir stays writable; declared allowances are
accepted by the guard. (The Deno half — the worker's command-line flags —
comes with PP5.)"""

from __future__ import annotations

import pytest

PROBE = '''
import socket, subprocess
from pathlib import Path
from buldoz_provider import project

class Probe(project.Resource):
    action: project.Input[str]
    target: project.Input[str] = project.input(required=False)
    probe_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx):
        action = desired["action"]
        if action == "run":
            subprocess.run(["true"], check=True)
        elif action == "net":
            socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()
        elif action == "write":
            Path(desired["target"]).write_text("x")
        (ctx.tmp / "scratch").write_text(action)  # its temp dir: always writable
        return {"probe_id": "p-" + action}

    def delete(self, identifier, prior, ctx):
        pass
'''

CASES = {
    "run": ("allow = { run = true }", "allow = { run = true }"),
    "net": ('allow = { net = ["hooks.internal"] }', "`allow.net`"),
    "write": ('allow = { write = ["out"] }', "`allow.write`"),
}


@pytest.mark.parametrize("action", sorted(CASES))
def test_pp10_python_guard(project, action):
    declared, named = CASES[action]
    boundary = project.root / "providers" / "probe"
    boundary.mkdir(parents=True)
    (boundary / "__init__.py").write_text(PROBE, "utf-8")
    (project.root / "out").mkdir()
    target = project.root / "out" / "file.txt"
    (project.root / "main.py").write_text(
        "from buldoz.providers import probe\n"
        f"probe.Probe('p', action={action!r}, target={str(target)!r})\n", "utf-8")

    # default: refused, naming the allow key; nothing applied
    project.write_toml('probe = { project = "providers/probe" }')
    refused = project.bdz("apply", "--yes")
    assert refused.code != 0
    message = refused.stdout + refused.stderr
    assert "PermissionError" in message and named in message and "[providers] probe" in message, message
    assert not target.exists()
    rows = project.bdz("state", "list", "--json")
    assert '"p"' not in rows.stdout

    # declared: the guard accepts it
    project.write_toml(f'probe = {{ project = "providers/probe", {declared} }}')
    applied = project.bdz("apply", "--yes")
    assert applied.code == 0, applied.stdout + applied.stderr
    if action == "write":
        assert target.read_text() == "x"
