"""RB-* (07 § E, step 13): `state rebuild` against the fake cloud.

Programs: conformance/fixtures/engine (all_types.py…) and
conformance/fixtures/rebuild."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud, fake_overlay  # noqa: F401 - fixtures
from engine.conftest import CONFIG, INSTANCE, SECRETS, STACK  # noqa: F401 - re-exported

import adapter
from conftest import FIXTURES


class Rebuild:
    """Programs, one SQLite store (deletable), one fake cloud."""

    def __init__(self, tmp: Path, cloud_socket: str, control, registry: Path = REGISTRY):  # noqa: F811
        self.tmp = tmp
        self.control = control
        self.registry = registry
        self.store_path = str(tmp / "state.db")
        self.program_dir = tmp / "prog"
        shutil.copytree(FIXTURES / "engine", self.program_dir, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(FIXTURES / "rebuild", self.program_dir, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {**os.environ, "BULDOZ_FAKE_SOCKET": cloud_socket, "BULDOZ_FAKE_REGISTRY": str(registry)},
        }}
        if registry != REGISTRY:  # another bundle: its own plain-provider overlay (extension-off run)
            self.providers["fake"]["plain_overlay"] = str(fake_overlay(registry, tmp / "overlay.json"))

    def run(self, program: str, *, plan_only: bool = False, strict: bool = False, stack: str = STACK,
            store_path: str | None = None, **config: Any) -> dict[str, Any]:
        return adapter.run(
            str(self.program_dir / program), stack=stack, store_path=store_path or self.store_path,
            providers=self.providers, registries={"fake": str(self.registry)},
            config={**CONFIG, **{k: str(v) for k, v in config.items()}}, secrets=SECRETS,
            answers={"secrets": list(SECRETS)}, plan_only=plan_only, strict=strict,
        )

    def plan(self, program: str, **kwargs: Any) -> dict[str, Any]:
        return self.run(program, plan_only=True, **kwargs)

    def rebuild(self, program: str | None, *, dry_run: bool = False, prune: bool = False,
                backends: dict | None = None, stack: str = STACK, settings: dict | None = None,
                **config: Any) -> dict[str, Any]:
        return adapter.rebuild(
            str(self.program_dir / program) if program else None, stack=stack, store_path=self.store_path,
            providers=self.providers, registries={"fake": str(self.registry)}, backends=backends,
            config={**CONFIG, **{k: str(v) for k, v in config.items()}}, secrets=SECRETS,
            answers={"secrets": list(SECRETS)}, dry_run=dry_run, prune=prune, store_id=self.store_id(),
            settings=settings,
        )

    def store_id(self) -> str | None:
        if not hasattr(self, "_store_id") and Path(self.store_path).exists():
            self._store_id = adapter.store_meta(self.store_path)["store_id"]
        return getattr(self, "_store_id", None)

    def lose_state(self) -> dict[str, dict[str, Any]]:
        """Delete the store (keeping its id for `state init --store-id`); returns the lost rows."""
        self.store_id()
        rows = self.state()
        for suffix in ("", "-wal", "-shm"):
            Path(self.store_path + suffix).unlink(missing_ok=True)
        return rows

    def lose_rows(self, *addresses: str, stack: str = STACK) -> dict[str, dict[str, Any]]:
        """Delete some rows of the store (test-only, no lease); returns them."""
        from buldoz_store.sqlite import SQLiteStore

        rows = self.state(stack=stack)
        store = SQLiteStore.open(self.store_path)
        try:
            for address in addresses:
                store.delete_resource(stack, address, rows[address]["row_version"], 10**9)
        finally:
            store.close()
        return {a: rows[a] for a in addresses}

    def state(self, include_gone: bool = False, stack: str = STACK) -> dict[str, dict[str, Any]]:
        return adapter.state(self.store_path, stack, include_gone=include_gone)

    def backends(self, rows: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """The backend instances of the rows (for a rebuild without the program)."""
        ids = {r["data"]["backend"] for r in rows.values()}
        # the config the programs' backends have (partition included: a plain
        # provider's pids are built by the engine from it, 05 § describe)
        return {b: {"kind": "fake", "config": dict(INSTANCE)} for b in ids}


@pytest.fixture
def rb(tmp_path, fake_cloud, control) -> Rebuild:  # noqa: F811 - fixtures
    return Rebuild(tmp_path, fake_cloud, control)


def kinds(result: dict[str, Any]) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def assert_done(result: dict[str, Any]) -> None:
    failed = {o["address"]: (o["status"], o.get("error")) for o in result["outcomes"].values() if o["status"] != "done"}
    assert not failed, failed
    assert result["status"] == "finished", result.get("message")


def tags_of(obj: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in obj["properties"].get("Tags") or []}
