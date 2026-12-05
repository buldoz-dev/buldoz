"""EN-* (07 § D): the engine end to end — real synth, observe, planner and
executor — against the fake cloud daemon through the fake provider, with a
SQLite state store. Programs live in conformance/fixtures/engine."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures

import adapter
from conftest import FIXTURES

PROGRAMS = FIXTURES / "engine"
STACK = "demo"
INSTANCE = {"partition": "fake", "account": "000000000001", "region": "eu-west-3"}
CONFIG = {"fake:region": INSTANCE["region"], "fake:account": INSTANCE["account"],
          "db_password": {"secret": "env:DB_PASSWORD"}}
SECRETS = {"env:DB_PASSWORD": "s3cret-password-0123456789"}


class Engine:
    """Runs one program against one store and one fake cloud."""

    def __init__(self, program_dir: Path, store_path: Path, cloud_socket: str):
        self.program_dir = program_dir
        self.store_path = str(store_path)
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {**os.environ, "BULDOZ_FAKE_SOCKET": cloud_socket, "BULDOZ_FAKE_REGISTRY": str(REGISTRY)},
        }}

    def run(self, program: str, plan_only: bool = False, settings: dict | None = None, **config):
        return adapter.run(
            str(self.program_dir / program), stack=STACK, store_path=self.store_path, providers=self.providers,
            registries={"fake": str(REGISTRY)}, config={**CONFIG, **config}, secrets=SECRETS,
            answers={"secrets": list(SECRETS)}, plan_only=plan_only, settings=settings,
        )

    def journal(self, run_id: str):
        return adapter.journal(self.store_path, run_id)

    def plan(self, program: str, **config):
        return self.run(program, plan_only=True, **config)

    def state(self, include_gone: bool = True):
        return adapter.state(self.store_path, STACK, include_gone)

    def info(self, run_id: str | None = None):
        return adapter.store_info(self.store_path, STACK, run_id)


@pytest.fixture
def engine(tmp_path, fake_cloud) -> Engine:  # noqa: F811 - fixture
    program_dir = tmp_path / "prog"
    shutil.copytree(PROGRAMS, program_dir, ignore=shutil.ignore_patterns("__pycache__"))
    return Engine(program_dir, tmp_path / "state.db", fake_cloud)
