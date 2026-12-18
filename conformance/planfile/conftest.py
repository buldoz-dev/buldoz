"""PL-* (07 § D, step 10): plan files applied in a fresh process.

The plan is made by ``python -m buldoz_engine plan`` and applied by
``python -m buldoz_engine apply --plan`` — another process, whose job
carries only the store, the providers and the secrets. The provider is
started through a wrapper script, the "binary" whose hash the plan pins
(PL-14 edits it). The registry bundle is a copy the tests can delete (PL-13)."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures
from engine.conftest import CONFIG, SECRETS, STACK

import adapter
from conftest import FIXTURES

MUTATING = {"create", "update", "delete", "tag", "untag", "put_secret"}


class PlanFiles:
    def __init__(self, tmp: Path, cloud_socket: str, control):  # noqa: F811
        self.tmp = tmp
        self.control = control
        self.store_path = str(tmp / "state.db")
        self.program_dir = tmp / "prog"
        shutil.copytree(FIXTURES / "planfile", self.program_dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.registry = tmp / "registry"
        shutil.copytree(REGISTRY, self.registry)
        self.plans = tmp / "plans"
        self.binary = tmp / "bin" / "fake-provider"
        self.binary.parent.mkdir()
        self.binary.write_text(f"#!{sys.executable}\nimport runpy\n"
                               "runpy.run_module('buldoz_fake.provider', run_name='__main__')\n")
        self.binary.chmod(self.binary.stat().st_mode | stat.S_IXUSR)
        self.providers = {"fake": {
            "command": [str(self.binary)],
            # no BULDOZ_FAKE_REGISTRY: the engine hands the provider its bundle
            # (a plan file's apply: the entries the plan embeds, 05 § describe)
            "env": {"BULDOZ_FAKE_SOCKET": cloud_socket, "PATH": os.environ.get("PATH", "")},
        }}
        self.jobs = 0

    def _config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return {**CONFIG, **{k: str(v) for k, v in cfg.items()}}

    # ------------------------------------------------------------------ in process

    def apply(self, **cfg: Any) -> dict[str, Any]:
        return adapter.run(str(self.program_dir / "main.py"), stack=STACK, store_path=self.store_path,
                           providers=self.providers, registries={"fake": str(self.registry)},
                           config=self._config(cfg), secrets=SECRETS, answers={"secrets": list(SECRETS)})

    # ------------------------------------------------------------------ plan files

    def _job_path(self) -> str:
        self.jobs += 1
        return str(self.tmp / f"job{self.jobs}.json")

    def plan_file(self, **cfg: Any) -> tuple[Path, dict[str, Any]]:
        job = {"program": str(self.program_dir / "main.py"), "stack": STACK, "store": f"sqlite:{self.store_path}",
               "providers": self.providers, "registries": {"fake": str(self.registry)},
               "config": self._config(cfg), "secrets": SECRETS, "answers": {"secrets": list(SECRETS)},
               "plan_dir": str(self.plans)}
        code, out, err = adapter.engine_command("plan", job, self._job_path())
        assert code == 0, (out, err[-3000:])
        return Path(out["plan_path"]), out

    def apply_file(self, path: Path | str, *args: str, secrets: dict[str, Any] | None = None
                   ) -> tuple[int, dict[str, Any], str]:
        job = {"store": f"sqlite:{self.store_path}", "providers": self.providers,
               "secrets": SECRETS if secrets is None else secrets}
        return adapter.engine_command("apply", job, self._job_path(), "--plan", str(path), *args)

    # ------------------------------------------------------------------ inspection

    def last_call(self) -> int:
        calls = self.control.control("calls")
        return calls[-1]["seq"] if calls else 0

    def mutations(self, since: int) -> list[dict[str, Any]]:
        return [c for c in self.control.control("calls", since=since) if c["op"] in MUTATING]

    def state(self) -> dict[str, dict[str, Any]]:
        return adapter.state(self.store_path, STACK, include_gone=True)

    def info(self, run_id: str | None = None) -> dict[str, Any]:
        return adapter.store_info(self.store_path, STACK, run_id)


@pytest.fixture
def pf(tmp_path, fake_cloud, control) -> PlanFiles:  # noqa: F811
    return PlanFiles(tmp_path, fake_cloud, control)
