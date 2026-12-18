"""MV-* (07 § Moves, spec 14): several stacks of one SQLite store against one
fake cloud, every stack running ``fixtures/moves/stack.py`` with its own
``spec``. Crashed runs go through ``adapter.engine_process`` (SIGKILL at the
X crash points); ``recover`` and the other runs are in-process."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sys
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures
from engine.conftest import CONFIG, SECRETS

import adapter
from conftest import FIXTURES

PROGRAM = FIXTURES / "moves" / "stack.py"
# A crashed engine's lease must expire before recover can take it over.
CRASH_SETTINGS = {"lease_ttl": 1.5}  # renewals every TTL/3 must survive a busy 2-vCPU runner (crash job runs 4-wide)
SRC, DST = "legacy", "net"


def tagged(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "kind": "tagged", **extra}


class Moves:
    def __init__(self, tmp: Path, cloud_socket: str, control):  # noqa: F811
        self.tmp = tmp
        self.store_path = str(tmp / "state.db")
        self.control = control
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {**os.environ, "BULDOZ_FAKE_SOCKET": cloud_socket, "BULDOZ_FAKE_REGISTRY": str(REGISTRY)},
        }}
        (tmp / "prog").mkdir()
        self.program = str(tmp / "prog" / "stack.py")
        shutil.copy(PROGRAM, self.program)
        self.jobs = 0

    def _config(self, stack: str, spec: dict[str, Any] | None, keeper: str | None = None) -> dict[str, Any]:
        return {**CONFIG, "keeper": keeper or stack, "spec": json.dumps(spec or {})}

    # ------------------------------------------------------------------ runs

    def run(self, stack: str, spec: dict[str, Any] | None = None, *, plan_only: bool = False,
            settings: dict | None = None, store_path: str | None = None, recover_only: bool = False,
            keeper: str | None = None) -> dict[str, Any]:
        return adapter.run(self.program, stack=stack, store_path=store_path or self.store_path,
                           providers=self.providers, registries={"fake": str(REGISTRY)},
                           config=self._config(stack, spec, keeper), secrets=SECRETS, answers={"secrets": list(SECRETS)},
                           plan_only=plan_only, settings=settings, recover_only=recover_only)

    def plan(self, stack: str, spec: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        return self.run(stack, spec, plan_only=True, **kw)

    def recover(self, stack: str, spec: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        return self.run(stack, spec, recover_only=True, **kw)["recovery"]

    def job(self, stack: str, spec: dict[str, Any] | None, settings: dict | None = None) -> dict[str, Any]:
        return {"program": self.program, "stack": stack, "store": f"sqlite:{self.store_path}",
                "providers": self.providers, "registries": {"fake": str(REGISTRY)},
                "config": self._config(stack, spec), "secrets": SECRETS, "answers": {"secrets": list(SECRETS)},
                "settings": {**CRASH_SETTINGS, **(settings or {})}}

    def start(self, stack: str, spec: dict[str, Any] | None, fault: str | None = None,
              settings: dict | None = None):
        self.jobs += 1
        return adapter.engine_process("run", self.job(stack, spec, settings),
                                      str(self.tmp / f"job{self.jobs}.json"), fault=fault)

    def crash(self, stack: str, spec: dict[str, Any] | None, fault: str, settings: dict | None = None) -> None:
        proc = self.start(stack, spec, fault, settings)
        out, err = proc.communicate(timeout=120)
        kill_group(proc)
        if proc.returncode != -signal.SIGKILL:
            raise AssertionError(f"crash point {fault} not reached (exit {proc.returncode}):\n"
                                 f"{out.decode()[-2000:]}\n{err.decode()[-3000:]}")

    # ------------------------------------------------------------------ inspection

    def state(self, stack: str) -> dict[str, dict[str, Any]]:
        return adapter.state(self.store_path, stack, include_gone=True)

    def row(self, stack: str, address: str) -> dict[str, Any] | None:
        row = self.state(stack).get(address)
        return row["data"] if row else None

    def open_entries(self, stack: str) -> list[dict[str, Any]]:
        return adapter.store_info(self.store_path, stack)["open_journal"]

    def objects(self, type_name: str | None = None) -> list[dict[str, Any]]:
        return self.control.control("objects", type=type_name)

    def obj(self, pid: str) -> dict[str, Any]:
        return next(o for o in self.objects() if o["pid"] == pid)

    def calls(self, since: int = 0) -> list[dict[str, Any]]:
        return self.control.control("calls", since=since)

    def last_call(self) -> int:
        calls = self.calls()
        return calls[-1]["seq"] if calls else 0

    def mutations(self, since: int) -> list[dict[str, Any]]:
        return [c for c in self.calls(since) if c["op"] in ("create", "update", "delete")]


def tags_of(obj: dict[str, Any]) -> dict[str, str]:
    raw = obj["properties"].get("Tags") or []
    return {t["Key"]: t["Value"] for t in raw} if isinstance(raw, list) else dict(raw)


def kinds(result: dict[str, Any]) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def assert_done(result: dict[str, Any]) -> None:
    failed = {o["address"]: (o["status"], o.get("error")) for o in result["outcomes"].values()
              if o["status"] != "done"}
    assert not failed, failed
    assert result["status"] == "finished", result.get("message")


def kill_group(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


@pytest.fixture
def moves(tmp_path, fake_cloud, control) -> Moves:  # noqa: F811 - fixtures
    return Moves(tmp_path, fake_cloud, control)
