"""EN-40…42, DR-* (07 § D, step 11): refresh modes, freshness, drift and
``--strict`` against the fake cloud. Program: conformance/fixtures/drift."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures
from engine.conftest import CONFIG, INSTANCE, SECRETS, STACK  # noqa: F401 - re-exported

import adapter
from conftest import FIXTURES

PROGRAM = "drift.py"
MUTATING = {"create", "update", "delete", "tag", "untag", "put_secret"}
OBSERVING = {"list", "read", "events"}


class Drift:
    """One program, one SQLite store, one fake cloud."""

    def __init__(self, tmp: Path, cloud_socket: str, control):  # noqa: F811
        self.tmp = tmp
        self.control = control
        self.store_path = str(tmp / "state.db")
        self.program_dir = tmp / "prog"
        shutil.copytree(FIXTURES / "drift", self.program_dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {**os.environ, "BULDOZ_FAKE_SOCKET": cloud_socket, "BULDOZ_FAKE_REGISTRY": str(REGISTRY)},
        }}

    def run(self, *, plan_only: bool = False, strict: bool = False, refresh: str = "auto",
            refresh_only: bool = False, settings: dict | None = None, **config: Any) -> dict[str, Any]:
        return adapter.run(
            str(self.program_dir / PROGRAM), stack=STACK, store_path=self.store_path, providers=self.providers,
            registries={"fake": str(REGISTRY)}, config={**CONFIG, **{k: str(v) for k, v in config.items()}},
            secrets=SECRETS, answers={"secrets": list(SECRETS)}, plan_only=plan_only, settings=settings,
            strict=strict, refresh=refresh, refresh_only=refresh_only,
        )

    def plan(self, **kwargs: Any) -> dict[str, Any]:
        return self.run(plan_only=True, **kwargs)

    def command(self, command: str, **job: Any) -> tuple[int, dict[str, Any], str]:
        """``python -m buldoz_engine <command>`` in a fresh process (exit codes)."""
        config = {**CONFIG, **{k: str(v) for k, v in job.pop("config", {}).items()}}
        full = {"program": str(self.program_dir / PROGRAM), "stack": STACK, "store": self.store_path,
                "providers": self.providers, "registries": {"fake": str(REGISTRY)}, "config": config,
                "secrets": SECRETS, "answers": {"secrets": list(SECRETS)},
                "plan_dir": str(self.tmp / "plans"), **job}
        (self.tmp / "plans").mkdir(exist_ok=True)
        return adapter.engine_command(command, full, str(self.tmp / f"{command}.job.json"))

    def state(self) -> dict[str, dict[str, Any]]:
        return adapter.state(self.store_path, STACK, include_gone=False)

    # -- cloud
    def seq(self) -> int:
        calls = self.control.control("calls")
        return calls[-1]["seq"] if calls else 0

    def calls(self, since: int, ops: set[str] | None = None, type_name: str | None = None) -> list[dict]:
        return [c for c in self.control.control("calls", since=since)
                if (ops is None or c["op"] in ops) and (type_name is None or c["type"] == type_name)]

    def obj(self, address: str) -> dict[str, Any]:
        pid = self.state()[address]["data"]["pid"]
        [found] = [o for o in self.control.control("objects") if o["pid"] == pid]
        return found

    def mutate(self, address: str, **patch: Any) -> None:
        self.control.control("mutate", pid=self.state()[address]["data"]["pid"], patch=patch)


@pytest.fixture
def drift(tmp_path, fake_cloud, control) -> Drift:  # noqa: F811 - fixtures
    return Drift(tmp_path, fake_cloud, control)


def tags_of(obj: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in obj["properties"].get("Tags") or []}


def kinds(result: dict[str, Any]) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def assert_done(result: dict[str, Any]) -> None:
    failed = {o["address"]: (o["status"], o.get("error")) for o in result["outcomes"].values() if o["status"] != "done"}
    assert not failed, failed
    assert result["status"] == "finished", result.get("message")
