"""PP-* (07 § Conformance → 19 § Conformance): project providers, through the
real ``bdz`` script in a project directory. The registry cache and the
worker-start marker (``PP_RAN_DIR``, one file per worker import) live under
the test's tmp dir, so launches are counted and nothing touches the user's
``~/.cache``. The sample provider's own store (``PP_STORE``, JSON per type)
and its call log (``PP_CALLS``: ``{op, type, phase}`` per operation) live
there too (fixtures/project/hooks)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from conftest import FIXTURES

BDZ = Path(sys.executable).parent / "bdz"

TOML = """\
[project]
name = "shop"
entry = "main.py"
stack = "demo"

[store]
url = "sqlite:.buldoz/state.db"

[providers]
{providers}
"""

# 19 § Allowances (deny-all): the sample writes its store, call log and
# start markers, and nothing else — declared like any provider would.
PROVIDER = ('hooks = {{ project = "providers/hooks", '
            'env = {{ PP_RAN_DIR = "{ran}", PP_STORE = "{store}", PP_CALLS = "{calls}" }}, '
            'allow = {{ write = ["{ran}", "{store}", "{calls}"] }}{extra} }}')


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("BULDOZ_")}
    for name in ("BULDOZ_FAKE_EXTENSION", "BULDOZ_PLAIN_OVERLAYS"):  # the extension-off run (step 17)
        if name in os.environ:
            base[name] = os.environ[name]
    return {**base, **(extra or {})}


@dataclass
class Result:
    code: int
    stdout: str
    stderr: str


class Project:
    def __init__(self, root: Path):
        self.root = root
        self.cache = root / "xdg-cache"
        self.ran = root / "ran"
        self.store = root / "pp-store"
        self.calls_file = root / "pp-calls.jsonl"
        shutil.copytree(FIXTURES / "project" / "hooks", root / "providers" / "hooks")
        shutil.copy(FIXTURES / "project" / "main.py", root / "main.py")
        self.write_toml()

    def write_toml(self, providers: str | None = None, *, extra: str = "") -> None:
        """``buldoz.toml`` with the sample provider (``extra``: more keys of
        its entry, ``, code = [...]``) or the ``providers`` lines given."""
        line = (PROVIDER.format(ran=self.ran, store=self.store, calls=self.calls_file, extra=extra)
                if providers is None else providers)
        (self.root / "buldoz.toml").write_text(TOML.replace("{providers}", line), "utf-8")

    def program(self, body: str) -> None:
        """Replace ``main.py`` (``from buldoz.providers import hooks`` prepended)."""
        (self.root / "main.py").write_text("from buldoz import export  # noqa: F401\n"
                                           "from buldoz.providers import hooks\n" + body, "utf-8")

    def bdz(self, *args: str, timeout: float = 180, env: dict[str, str] | None = None) -> Result:
        full = clean_env({"XDG_CACHE_HOME": str(self.cache), "PP_RAN_DIR": str(self.ran), **(env or {})})
        proc = subprocess.run([str(BDZ), *args], cwd=self.root, env=full,
                              capture_output=True, text=True, timeout=timeout)
        return Result(proc.returncode, proc.stdout, proc.stderr)

    def ok(self, *args: str, **kwargs) -> Result:
        """``bdz`` that must succeed (exit 0)."""
        result = self.bdz(*args, **kwargs)
        assert result.code == 0, f"bdz {' '.join(args)} -> {result.code}\n{result.stdout}\n{result.stderr}"
        return result

    def plan(self, *args: str, **kwargs) -> dict:
        """``bdz plan --json`` → the plan artifact (its ``plan`` event)."""
        result = self.bdz("plan", "--json", *args, **kwargs)
        for line in result.stdout.splitlines():
            event = json.loads(line)
            if event.get("event") == "plan":
                return {**event, "_code": result.code}
        raise AssertionError(f"no plan event (exit {result.code})\n{result.stdout}\n{result.stderr}")

    # -- the sample provider's side --------------------------------------------------

    def calls(self) -> list[dict]:
        """The call log so far (and truncate it): ``[{op, type, phase}]``."""
        if not self.calls_file.is_file():
            return []
        lines = self.calls_file.read_text("utf-8").splitlines()
        self.calls_file.write_text("", "utf-8")
        return [json.loads(line) for line in lines if line]

    def objects(self, type_name: str) -> dict:
        """The provider's own store of a type (``Webhook``…): ``{id: values}``."""
        file = self.store / f"{type_name}.json"
        return json.loads(file.read_text("utf-8")) if file.is_file() else {}

    def edit(self, type_name: str, ident: str, **values) -> None:
        """Change an object out of band, in the provider's own store."""
        data = self.objects(type_name)
        data[ident].update(values)
        (self.store / f"{type_name}.json").write_text(json.dumps(data), "utf-8")

    def marker_history(self) -> list[dict]:
        file = self.store / "Marker.history.json"
        return json.loads(file.read_text("utf-8"))["calls"] if file.is_file() else []

    def control(self, name: str, value: dict) -> None:
        """``inject.json`` / ``crash.json`` of the sample provider (one shot each)."""
        self.store.mkdir(parents=True, exist_ok=True)
        (self.store / f"{name}.json").write_text(json.dumps(value), "utf-8")

    def row(self, address: str) -> dict:
        """The state row of ``address`` (``bdz state show --json``)."""
        result = self.ok("state", "show", address, "--json")
        for line in result.stdout.splitlines():
            event = json.loads(line)
            if event.get("event") == "row":
                return event["data"]
        raise AssertionError(result.stdout)

    @property
    def worker_starts(self) -> int:
        """Worker processes started so far (one marker file per import)."""
        return len(list(self.ran.glob("*"))) if self.ran.is_dir() else 0

    def bundles(self) -> list[Path]:
        registry = self.cache / "buldoz" / "registry"
        return sorted(p for p in registry.iterdir() if p.name.startswith("sha256:")) \
            if registry.is_dir() else []


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)
