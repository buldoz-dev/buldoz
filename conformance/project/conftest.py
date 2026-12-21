"""PP-* (07 § Conformance → 19 § Conformance): project providers, through the
real ``bdz`` script in a project directory. The registry cache and the
worker-start marker (``PP_RAN_DIR``, one file per worker import) live under
the test's tmp dir, so launches are counted and nothing touches the user's
``~/.cache``."""

from __future__ import annotations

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

PROVIDER = 'hooks = {{ project = "providers/hooks", env = {{ PP_RAN_DIR = "{ran}" }} }}'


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
        shutil.copytree(FIXTURES / "project" / "hooks", root / "providers" / "hooks")
        shutil.copy(FIXTURES / "project" / "main.py", root / "main.py")
        self.write_toml()

    def write_toml(self, providers: str | None = None) -> None:
        line = PROVIDER.format(ran=self.ran) if providers is None else providers
        (self.root / "buldoz.toml").write_text(TOML.replace("{providers}", line), "utf-8")

    def bdz(self, *args: str, timeout: float = 180) -> Result:
        env = clean_env({"XDG_CACHE_HOME": str(self.cache), "PP_RAN_DIR": str(self.ran)})
        proc = subprocess.run([str(BDZ), *args], cwd=self.root, env=env,
                              capture_output=True, text=True, timeout=timeout)
        return Result(proc.returncode, proc.stdout, proc.stderr)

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
