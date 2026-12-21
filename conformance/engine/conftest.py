"""EN-* (07 § D): the engine end to end — real synth, observe, planner and
executor — against the fake cloud daemon through the fake provider, with a
SQLite state store. Programs live in conformance/fixtures/engine."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures

import adapter
from buldoz_core import digest
from conftest import FIXTURES, load_json

PROGRAMS = FIXTURES / "engine"
STACK = "demo"
INSTANCE = {"partition": "fake", "account": "000000000001", "region": "eu-west-3"}
CONFIG = {"fake:region": INSTANCE["region"], "fake:account": INSTANCE["account"],
          "db_password": {"secret": "env:DB_PASSWORD"}}
SECRETS = {"env:DB_PASSWORD": "s3cret-password-0123456789"}


class Engine:
    """Runs one program against one store and one fake cloud."""

    def __init__(self, program_dir: Path, store_path: Path, cloud_socket: str, stack: str = STACK):
        self.registry = REGISTRY  # the engine's bundle (project_registry: the fake's plus a project layer)
        self.program_dir = program_dir
        self.store_path = str(store_path)
        self.stack = stack
        self.cloud_socket = cloud_socket
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {**os.environ, "BULDOZ_FAKE_SOCKET": cloud_socket},  # the engine hands it its bundle
        }}

    def other(self, store_path: Path | None = None, stack: str = STACK) -> Engine:
        """Another installation (its own store) or another stack, same cloud."""
        other = Engine(self.program_dir, Path(store_path or self.store_path), self.cloud_socket, stack)
        other.registry = self.registry
        return other

    def run(self, program: str, plan_only: bool = False, settings: dict | None = None, strict: bool = False,
            **config):
        return adapter.run(
            str(self.program_dir / program), stack=self.stack, store_path=self.store_path, providers=self.providers,
            registries={"fake": str(self.registry)}, config={**CONFIG, **config}, secrets=SECRETS,
            answers={"secrets": list(SECRETS)}, plan_only=plan_only, settings=settings, strict=strict,
        )

    def journal(self, run_id: str):
        return adapter.journal(self.store_path, run_id)

    def plan(self, program: str, **config):
        return self.run(program, plan_only=True, **config)

    def state(self, include_gone: bool = True):
        return adapter.state(self.store_path, self.stack, include_gone)

    def info(self, run_id: str | None = None):
        return adapter.store_info(self.store_path, self.stack, run_id)


def fake_entry(type_name: str) -> dict[str, Any]:
    """The fake bundle's entry of ``type_name``."""
    return load_json(REGISTRY / "types" / (load_json(REGISTRY / "index.json")[type_name].split(":")[1] + ".json"))


def observe_lag_overlay(type_name: str, lag: str, reason: str) -> dict[str, Any]:
    """A project overlay declaring ``observe.lag`` on a fake type (02 § observe)."""
    observe = fake_entry(type_name)["observe"]
    return {"type": type_name, "observe": {**observe, "lag": lag},
            "overrides": {"observe": {"base": digest(observe), "reason": reason}}}


def timeouts_overlay(type_name: str) -> dict[str, Any]:
    """A project overlay changing nothing but ``timeouts``: another entry hash
    for the type (EN-54)."""
    timeouts = fake_entry(type_name)["timeouts"]
    return {"type": type_name, "timeouts": {**timeouts, "create": "PT2M"},
            "overrides": {"timeouts": {"base": digest(timeouts), "reason": "EN-54: another entry"}}}


def project_registry(tmp: Path, name: str, overlays: list[dict[str, Any]]) -> Path:
    """The fake bundle with a ``project`` layer of ``overlays`` on top, built
    with the registry build tool (11 § Layers). The engine hands the fake
    provider the bundle it runs with (``BULDOZ_FAKE_REGISTRY``, 05 § describe)."""
    root = tmp / f"registry-{name}"
    curated = root / "curated"
    shutil.copytree(REGISTRY / "types", curated)
    (curated / "normalizers").mkdir()
    shutil.copy(REGISTRY / "normalizers" / "vectors.json", curated / "normalizers" / "vectors.json")
    project = root / "project"
    project.mkdir()
    for i, overlay in enumerate(overlays):
        (project / f"{i}.json").write_text(json.dumps(overlay))
    out = root / "bundle"
    adapter.registry_build([("curated", str(curated)), ("project", str(project))], ns="fake",
                           version=f"2026.12.0-{name}", out_dir=str(out),
                           backend_defaults=adapter.fake_backend_defaults())
    return out


@pytest.fixture
def engine(tmp_path, fake_cloud) -> Engine:  # noqa: F811 - fixture
    program_dir = tmp_path / "prog"
    shutil.copytree(PROGRAMS, program_dir, ignore=shutil.ignore_patterns("__pycache__"))
    return Engine(program_dir, tmp_path / "state.db", fake_cloud)
