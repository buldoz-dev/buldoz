"""RV-* (07 § D, step 14b): values from other stacks — exports as pointers,
``StackReference`` reads, readers — against the fake cloud.

Two stacks of one SQLite store: ``net`` (producer) and ``app`` (consumer),
both running conformance/fixtures/remote (``role`` config key)."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures
from engine.conftest import CONFIG, SECRETS

import adapter
from conftest import FIXTURES

NET, APP = "net", "app"
PASSWORD = SECRETS["env:DB_PASSWORD"]
SSM = "ssm:fake.default@/rv/pub"


class Remote:
    def __init__(self, tmp: Path, cloud_socket: str, control, settings: dict[str, Any]):  # noqa: F811
        self.tmp = tmp
        self.control = control
        self.store_path = str(tmp / "state.db")
        self.program_dir = tmp / "prog"
        shutil.copytree(FIXTURES / "remote", self.program_dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.plans = tmp / "plans"
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {"BULDOZ_FAKE_SOCKET": cloud_socket, "BULDOZ_FAKE_REGISTRY": str(REGISTRY),
                    "PATH": os.environ.get("PATH", "")},
        }}
        self.settings = settings
        self.jobs = 0

    @staticmethod
    def config(stack: str, cfg: dict[str, Any]) -> dict[str, Any]:
        return {**CONFIG, "role": stack, **{k: str(v) for k, v in cfg.items()}}

    def run(self, stack: str, *, settings: dict[str, Any] | None = None, plan_only: bool = False,
            strict: bool = False, **cfg: Any) -> dict[str, Any]:
        return adapter.run(str(self.program_dir / "main.py"), stack=stack, store_path=self.store_path,
                           providers=self.providers, registries={"fake": str(REGISTRY)},
                           config=self.config(stack, cfg), secrets=SECRETS,
                           answers={"secrets": [*SECRETS, SSM]}, plan_only=plan_only, strict=strict,
                           settings=dict(self.settings if settings is None else settings),
                           lock_path=str(self.tmp / f"{stack}.lock"))

    def net(self, **cfg: Any) -> dict[str, Any]:
        return self.run(NET, **cfg)

    def app(self, **cfg: Any) -> dict[str, Any]:
        return self.run(APP, **cfg)

    # ------------------------------------------------------------------ plan files

    def _job_path(self) -> str:
        self.jobs += 1
        return str(self.tmp / f"job{self.jobs}.json")

    def plan_file(self, stack: str, **cfg: Any) -> tuple[Path, dict[str, Any]]:
        job = {"program": str(self.program_dir / "main.py"), "stack": stack, "store": f"sqlite:{self.store_path}",
               "providers": self.providers, "registries": {"fake": str(REGISTRY)},
               "config": self.config(stack, cfg), "secrets": SECRETS, "answers": {"secrets": [*SECRETS, SSM]},
               "settings": self.settings, "plan_dir": str(self.plans), "lock_path": str(self.tmp / f"{stack}.lock")}
        code, out, err = adapter.engine_command("plan", job, self._job_path())
        assert code in (0, 2), (out, err[-3000:])
        return Path(out["plan_path"]), out

    def apply_file(self, path: Path) -> tuple[int, dict[str, Any], str]:
        job = {"store": f"sqlite:{self.store_path}", "providers": self.providers, "secrets": SECRETS,
               "settings": self.settings}
        return adapter.engine_command("apply", job, self._job_path(), "--plan", str(path))

    # ------------------------------------------------------------------ inspection

    def state(self, stack: str) -> dict[str, dict[str, Any]]:
        return adapter.state(self.store_path, stack)

    def exports(self, stack: str) -> tuple[dict[str, Any], int | None]:
        return adapter.exports(self.store_path, stack)

    def readers(self, stack: str) -> dict[str, list[dict[str, Any]]]:
        return adapter.readers(self.store_path, stack)

    def objects(self, type_name: str) -> list[dict[str, Any]]:
        return self.control.control("objects", type=type_name)

    def last_call(self) -> int:
        calls = self.control.control("calls")
        return calls[-1]["seq"] if calls else 0

    def mutations(self, since: int) -> list[dict[str, Any]]:
        return [c for c in self.control.control("calls", since=since)
                if c["op"] in ("create", "update", "delete", "tag")]

    def store(self):
        from buldoz_store.sqlite import SQLiteStore

        return SQLiteStore.open(self.store_path)


@pytest.fixture
def rv(tmp_path, fake_cloud, control) -> Remote:  # noqa: F811 - fixtures
    from sensitive.conftest import passphrase_settings

    return Remote(tmp_path, fake_cloud, control, passphrase_settings())


@pytest.fixture
def rv_kms(tmp_path, fake_cloud, control) -> Remote:  # noqa: F811 - fixtures
    from sensitive.conftest import kms_settings

    return Remote(tmp_path, fake_cloud, control, kms_settings())
