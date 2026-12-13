"""CR-* (07 § D, step 12): credentials per phase against the fake cloud.

Every provider phase gets its own fake identity, handed through a `file`
credential source (10 § Configuration; `buldoz.toml` parsing is step 18, so
the `[credentials]` table travels in `settings["credentials"]`). The fake
daemon logs which principal and phase made each call; `control` can expire a
session or deny a principal. Program: conformance/fixtures/credentials."""

from __future__ import annotations

import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures
from engine.conftest import CONFIG, INSTANCE, STACK

import adapter
from conftest import FIXTURES

PHASES = ("resolve", "observe", "secrets", "apply")
BACKEND = "fake.default"
SECRET_URI = "ssm:/app/db"
SECRET_REF = f"ssm:{BACKEND}@/app/db"
MUTATING = {"create", "update", "delete", "tag", "untag", "put_secret"}


class Creds:
    """One credential file per phase; ``secret_key`` is the material CR-06 hunts for."""

    def __init__(self, root: Path, account: str = INSTANCE["account"]):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.tag = uuid.uuid4().hex[:10]
        self.account = account
        self.material: dict[str, str] = {}
        for phase in PHASES:
            self.write(phase)

    def principal(self, phase: str) -> str:
        return f"fake:{self.account}:role/buldoz-{phase}"

    def path(self, phase: str) -> Path:
        return self.root / f"{phase}.json"

    def write(self, phase: str, *, session: str | None = None, account: str | None = None) -> None:
        key = f"FAKESECRETKEY-{phase}-{self.tag}"
        self.material[phase] = key
        self.path(phase).write_text(json.dumps({
            "principal": self.principal(phase), "account": account or self.account,
            "access_key_id": f"FAKEAKID{phase.upper()}", "secret_key": key,
            "session": session or f"{phase}-1",
        }))

    def config(self) -> dict[str, Any]:
        return {BACKEND: {phase: {"source": "file", "path": str(self.path(phase))} for phase in PHASES}}


class Phased:
    """The credentials program, one SQLite store, one fake cloud."""

    def __init__(self, tmp: Path, cloud_socket: str, control):  # noqa: F811
        self.tmp = tmp
        self.control = control
        self.store_path = str(tmp / "state.db")
        self.program_dir = tmp / "prog"
        shutil.copytree(FIXTURES / "credentials", self.program_dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.plans = tmp / "plans"
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {"BULDOZ_FAKE_SOCKET": cloud_socket, "BULDOZ_FAKE_REGISTRY": str(REGISTRY),
                    "PATH": os.environ.get("PATH", "")},
        }}
        self.creds = Creds(tmp / "creds")
        self.jobs = 0
        # the world the program reads: a legacy (unowned) object and the secret
        control.control("create", instance=INSTANCE, type="fake:Tagged",
                        properties={"Name": "legacy-1", "Tags": [{"Key": "legacy", "Value": "yes"}]})
        control.cloud("put_secret", uri=SECRET_URI, value="db-password-v1-0123456789")

    def config(self, **cfg: Any) -> dict[str, Any]:
        return {**CONFIG, "db_password": {"secret": SECRET_REF}, **{k: str(v) for k, v in cfg.items()}}

    def settings(self, creds: Creds | None = None, **extra: Any) -> dict[str, Any]:
        return {"credentials": (creds or self.creds).config(), **extra}

    def run(self, *, plan_only: bool = False, settings: dict[str, Any] | None = None, **kwargs: Any
            ) -> dict[str, Any]:
        cfg = {k: kwargs.pop(k) for k in list(kwargs) if k in ("size", "rev")}
        return adapter.run(str(self.program_dir / "main.py"), stack=STACK, store_path=self.store_path,
                           providers=self.providers, registries={"fake": str(REGISTRY)}, config=self.config(**cfg),
                           secrets={}, plan_only=plan_only,
                           settings=self.settings() if settings is None else settings, **kwargs)

    # ------------------------------------------------------------------ processes

    def _job_path(self) -> str:
        self.jobs += 1
        return str(self.tmp / f"job{self.jobs}.json")

    def job(self, creds: Creds | None = None, **cfg: Any) -> dict[str, Any]:
        return {"program": str(self.program_dir / "main.py"), "stack": STACK, "store": f"sqlite:{self.store_path}",
                "providers": self.providers, "registries": {"fake": str(REGISTRY)}, "config": self.config(**cfg),
                "secrets": {}, "settings": self.settings(creds), "plan_dir": str(self.plans)}

    def command(self, command: str, job: dict[str, Any], *args: str) -> tuple[int, dict[str, Any], str]:
        return adapter.engine_command(command, job, self._job_path(), *args)

    # ------------------------------------------------------------------ inspection

    def calls(self) -> list[dict[str, Any]]:
        return self.control.control("calls")

    def state(self) -> dict[str, dict[str, Any]]:
        return adapter.state(self.store_path, STACK)


@pytest.fixture
def phased(tmp_path, fake_cloud, control) -> Phased:  # noqa: F811 - fixtures
    return Phased(tmp_path, fake_cloud, control)
