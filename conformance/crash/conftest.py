"""Crash tests (07 § Fault hooks, EN-20…29, PL-11): the engine runs as its own
process (``adapter.engine_process``) and dies by ``SIGKILL`` — either by
itself at an engine-side crash point (``BULDOZ_FAULT``), or killed by the
harness when the fake cloud holds a response (``crash_at`` C2/C3). Then
``recover`` runs (in-process: it is not the code under crash), then one apply
and a plan, and the cloud and the state are checked: no duplicate, no lost
object, plan empty.

No sleeps as synchronization: the harness waits on the daemon's held-response
events or on the engine process's exit. Crashed jobs use a short lease TTL so
recover takes the lease over quickly."""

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
from engine.conftest import CONFIG, SECRETS, STACK

import adapter
from conftest import FIXTURES

PROGRAM = FIXTURES / "crash" / "one.py"
# A crashed engine's lease must expire before recover can take it over. Not
# shorter: on a slow CI runner the engine missed a 0.6 s renewal before
# reaching its crash point (LeaseExpired instead of the crash; #23, #34).
CRASH_SETTINGS = {"lease_ttl": 1.5}
TYPES = {"tagged": "fake:Tagged", "named": "fake:Named", "named_auto": "fake:Named", "opaque": "fake:Opaque",
         "late": "fake:TaggedLate", "slow": "fake:Slow", "composite": "fake:Composite",
         "secretive": "fake:Secretive", "pair": "fake:Tagged"}


class Crash:
    def __init__(self, tmp: Path, cloud_socket: str, control):  # noqa: F811
        self.tmp = tmp
        self.store_path = str(tmp / "state.db")
        self.control = control
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {**os.environ, "BULDOZ_FAKE_SOCKET": cloud_socket, "BULDOZ_FAKE_REGISTRY": str(REGISTRY)},
        }}
        self.registry = REGISTRY  # the engine's bundle (engine.conftest.project_registry to layer it)
        self.program = str(tmp / "prog" / "one.py")
        (tmp / "prog").mkdir()
        shutil.copy(PROGRAM, self.program)
        self.jobs = 0
        self.secrets = dict(SECRETS)  # a test may change a secret's value between runs

    # ------------------------------------------------------------------ runs

    def _config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return {**CONFIG, **{k: str(v) for k, v in cfg.items()}}

    def apply(self, plan_only: bool = False, settings: dict | None = None, **cfg: Any) -> dict[str, Any]:
        return adapter.run(self.program, stack=STACK, store_path=self.store_path, providers=self.providers,
                           registries={"fake": str(self.registry)}, config=self._config(cfg), secrets=self.secrets,
                           answers={"secrets": list(self.secrets)}, plan_only=plan_only, settings=settings)

    def plan(self, **cfg: Any) -> dict[str, Any]:
        return self.apply(plan_only=True, **cfg)

    def recover(self, **cfg: Any) -> dict[str, Any]:
        result = adapter.run(self.program, stack=STACK, store_path=self.store_path, providers=self.providers,
                             registries={"fake": str(self.registry)}, config=self._config(cfg), secrets=self.secrets,
                             answers={"secrets": list(self.secrets)}, recover_only=True)
        return result["recovery"]

    def job(self, settings: dict | None = None, **cfg: Any) -> dict[str, Any]:
        return {"program": self.program, "stack": STACK, "store": f"sqlite:{self.store_path}",
                "providers": self.providers, "registries": {"fake": str(self.registry)}, "config": self._config(cfg),
                "secrets": self.secrets, "answers": {"secrets": list(self.secrets)},
                "settings": {**CRASH_SETTINGS, **(settings or {})}}

    def crash(self, fault: str, settings: dict | None = None, **cfg: Any) -> int:
        """Run with an engine-side crash point; returns the exit status (-9 when it fired)."""
        self.jobs += 1
        proc = adapter.engine_process("run", self.job(settings, **cfg), str(self.tmp / f"job{self.jobs}.json"),
                                      fault=fault)
        out, err = proc.communicate(timeout=120)
        _kill_group(proc)
        if proc.returncode != -signal.SIGKILL:
            raise AssertionError(f"crash point {fault} not reached (exit {proc.returncode}):\n"
                                 f"{out.decode()[-2000:]}\n{err.decode()[-3000:]}")
        return proc.returncode

    def crash_held(self, point: str, op: str, type_name: str, settings: dict | None = None, **cfg: Any) -> dict:
        """C2/C3 (07 § Fault hooks): the fake holds the response of the matching
        call; the harness SIGKILLs the engine (its whole process group) on the
        event, then abandons the held call."""
        self.control.control("crash_at", point=point, op=op, type=type_name)
        self.jobs += 1
        proc = adapter.engine_process("run", self.job(settings, **cfg), str(self.tmp / f"job{self.jobs}.json"))
        try:
            event = self.control.control("wait_event", timeout=60)
            if event is None:
                out, err = proc.communicate(timeout=5) if proc.poll() is not None else (b"", b"")
                raise AssertionError(f"{point} on {op} {type_name} never reached (exit {proc.poll()}):\n"
                                     f"{out.decode()[-2000:]}\n{err.decode()[-3000:]}")
        finally:
            _kill_group(proc)
            proc.communicate(timeout=30)
        self.control.control("abandon", event_id=event["id"])
        return event

    # ------------------------------------------------------------------ inspection

    def objects(self, type_name: str) -> list[dict[str, Any]]:
        return self.control.control("objects", type=type_name)

    def calls(self, since: int = 0) -> list[dict[str, Any]]:
        return self.control.control("calls", since=since)

    def last_call(self) -> int:
        calls = self.calls()
        return calls[-1]["seq"] if calls else 0

    def state(self) -> dict[str, dict[str, Any]]:
        return adapter.state(self.store_path, STACK, include_gone=True)

    def row(self, address: str = "res") -> dict[str, Any] | None:
        row = self.state().get(address)
        return row["data"] if row else None

    def open_entries(self) -> list[dict[str, Any]]:
        return adapter.store_info(self.store_path, STACK)["open_journal"]

    def converge(self, **cfg: Any) -> dict[str, Any]:
        """One apply, then the plan must be empty (EN-20's end condition)."""
        applied = self.apply(**cfg)
        assert applied["status"] == "finished", json.dumps(applied, indent=1, default=str)[:3000]
        planned = self.plan(**cfg)
        assert planned["actions"] == [], json.dumps(planned["actions"], indent=1, default=str)[:3000]
        assert self.open_entries() == []
        return applied


def _kill_group(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


@pytest.fixture
def crash(tmp_path, fake_cloud, control) -> Crash:  # noqa: F811 - fixtures
    harness = Crash(tmp_path, fake_cloud, control)
    # The program's `keeper` exists before every crashed run, so each crash
    # point fires on the resource under test (one action per run).
    harness.converge(kind="none")
    return harness
