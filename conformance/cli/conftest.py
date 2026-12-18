"""CL-* (07 § CLI): the real `bdz` console script, run as a subprocess in a
project directory (`buldoz.toml`, `main.py`, a SQLite store under
`.buldoz/`), against the fake cloud daemon through the fake provider."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures

import adapter
from conftest import FIXTURES

BDZ = Path(sys.executable).parent / "bdz"
PROGRAMS = FIXTURES / "cli"

TOML = """\
[project]
name = "shop"
entry = "{entry}"
stack = "demo-{{stage}}"

[config]
stage = "dev"
"fake:region" = "eu-west-3"
"fake:account" = "000000000001"

[store]
url = "sqlite:.buldoz/state.db"

[registries]
fake = {{ path = "{registry}" }}

[providers]
fake = {{ command = ["python", "-m", "buldoz_fake.provider"], env = {{ BULDOZ_FAKE_SOCKET = "{socket}", BULDOZ_FAKE_REGISTRY = "{registry}" }} }}
{extra}
"""


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The test process's environment without its ``BULDOZ_*`` settings, but
    those of the extension-off run (step 17), which every ``bdz`` must see."""
    base = {k: v for k, v in os.environ.items() if not k.startswith("BULDOZ_")}
    for name in ("BULDOZ_FAKE_EXTENSION", "BULDOZ_PLAIN_OVERLAYS"):
        if name in os.environ:
            base[name] = os.environ[name]
    return {**base, **(extra or {})}


@dataclass
class Result:
    code: int
    stdout: str
    stderr: str
    events: list[dict[str, Any]] = field(default_factory=list)

    def event(self, kind: str) -> dict[str, Any]:
        found = [e for e in self.events if e.get("event") == kind]
        assert found, (kind, self.events, self.stderr)
        return found[-1]


class Project:
    def __init__(self, root: Path, socket: str):
        self.root = root
        self.socket = socket
        self.write_toml()
        for program in PROGRAMS.glob("*.py"):
            shutil.copy(program, root / program.name)

    def write_toml(self, extra: str = "", entry: str = "main.py") -> None:
        (self.root / "buldoz.toml").write_text(
            TOML.format(registry=REGISTRY, socket=self.socket, extra=extra, entry=entry), "utf-8")

    def bdz(self, *args: str, env: dict[str, str] | None = None, stdin: str | None = None,
            timeout: float = 180) -> Result:
        proc = subprocess.run([str(BDZ), *args], cwd=self.root, env=clean_env(env), input=stdin,
                              capture_output=True, text=True, timeout=timeout)
        events = []
        if "--json" in args:
            for line in proc.stdout.splitlines():
                if line.strip():
                    events.append(json.loads(line))
        return Result(proc.returncode, proc.stdout, proc.stderr, events)

    @property
    def store_path(self) -> str:
        return str(self.root / ".buldoz" / "state.db")

    def state(self, stack: str = "demo-dev") -> dict[str, dict[str, Any]]:
        return adapter.state(self.store_path, stack, include_gone=False)


@pytest.fixture
def project(tmp_path, fake_cloud) -> Project:  # noqa: F811 - fixture
    root = tmp_path / "shop"
    root.mkdir()
    return Project(root, fake_cloud)
