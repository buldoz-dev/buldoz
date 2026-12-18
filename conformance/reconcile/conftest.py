"""RC-* (07 § RC, 17-reconciler.md): a local git repository holding the
program (``buldoz.toml``, ``main.py``, the committed ``buldoz.lock``), a
SQLite store, the fake cloud. Iterations run as ``bdz reconcile`` processes;
the queue is the SQLite implementation (or the in-memory one, fake clock)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures

BDZ = Path(sys.executable).parent / "bdz"

PROGRAM = '''\
"""RC-*: one resource whose size follows the config value v."""
from buldoz import Config, export
from buldoz.providers import fake

config = Config()
thing = fake.Tagged("thing", size=int(config.get("v") or "1"))
export("thing_id", thing.id)
'''

TOML = """\
[project]
name = "rc"
entry = "main.py"
stack = "unused"

[config]
v = "{v}"
"fake:region" = "eu-west-3"
"fake:account" = "000000000001"

[registries]
fake = {{ path = "{registry}" }}

[providers]
fake = {{ command = ["python", "-m", "buldoz_fake.provider"], env = {{ BULDOZ_FAKE_SOCKET = "{socket}", BULDOZ_FAKE_REGISTRY = "{registry}" }} }}
{extra}
"""

GIT_ENV = {"GIT_AUTHOR_NAME": "rc", "GIT_AUTHOR_EMAIL": "rc@example.invalid", "GIT_COMMITTER_NAME": "rc",
           "GIT_COMMITTER_EMAIL": "rc@example.invalid", "GIT_CONFIG_NOSYSTEM": "1"}


class Repo:
    """The source repository: ``commit(v=…)`` writes the program and returns the commit."""

    def __init__(self, root: Path, socket: str):
        self.root = root
        self.socket = socket
        root.mkdir(parents=True)
        self.git("init", "--quiet", "--initial-branch=main")

    def git(self, *args: str) -> str:
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **GIT_ENV,
               "HOME": str(self.root)}
        return subprocess.run(["git", *args], cwd=self.root, env=env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, v: int = 1, *, extra: str = "", program: str = PROGRAM, path: str = ".",
               message: str | None = None) -> str:
        from buldoz_core.registry import Bundle
        from buldoz_engine.lock import LockFile
        from buldoz_engine.registry_pins import pin_registries

        target = self.root / path
        target.mkdir(parents=True, exist_ok=True)
        (target / "buldoz.toml").write_text(
            TOML.format(v=v, registry=REGISTRY, socket=self.socket, extra=extra), "utf-8")
        (target / "main.py").write_text(program, "utf-8")
        lock = LockFile.load(target / "buldoz.lock")  # committed, read in strict mode (lock: repo)
        pin_registries(lock, {"fake": Bundle.open(str(REGISTRY))}, "resolve")
        lock.save()
        self.git("add", "-A")
        self.git("commit", "--quiet", "--allow-empty", "-m", message or f"v={v}")
        return self.git("rev-parse", "HEAD")


class RC:
    def __init__(self, tmp_path: Path, socket: str):
        from buldoz_store.sqlite import SQLiteStore

        self.tmp = tmp_path
        self.socket = socket
        self.repo = Repo(tmp_path / "repo", socket)
        self.store_path = tmp_path / "state.db"
        self.store_url = f"sqlite:{self.store_path}"
        self.cache = tmp_path / "cache"
        SQLiteStore.init(self.store_path).close()

    def open(self):
        from buldoz_store.sqlite import SQLiteStore

        return SQLiteStore.open(self.store_path)

    def enroll(self, stack: str = "app", **kwargs: Any) -> dict[str, Any]:
        from buldoz_engine.reconcile.records import make_enrollment, write_enrollment

        record = make_enrollment(stack=stack, git=str(self.repo.root), enrolled_at="2026-12-18T00:00:00Z",
                                 enrolled_by="local:test", **kwargs)
        store = self.open()
        try:
            write_enrollment(store, record)
        finally:
            store.close()
        return record

    def runs(self, stack: str, kind: str = "reconcile") -> list[dict[str, Any]]:
        """Runs of ``stack`` (oldest first): the store API has no listing yet (`bdz reconcile history`, later)."""
        db = sqlite3.connect(self.store_path)
        try:
            rows = db.execute("SELECT data, status FROM runs WHERE stack = ? ORDER BY run_id", (stack,)).fetchall()
        finally:
            db.close()
        runs = [{**json.loads(data), "status": status} for data, status in rows]
        return [r for r in runs if r.get("kind") == kind]

    def rows(self, stack: str = "app") -> dict[str, dict[str, Any]]:
        import adapter

        return adapter.state(str(self.store_path), stack, include_gone=False)

    def status(self, stack: str = "app") -> dict[str, Any] | None:
        from buldoz_engine.reconcile.records import read_status

        store = self.open()
        try:
            return read_status(store, stack)
        finally:
            store.close()

    def bdz_command(self, *args: str) -> list[str]:
        return [str(BDZ), *args, "--store", self.store_url, "--cache-dir", str(self.cache)] \
            if args and args[0] == "reconcile" and (len(args) < 2 or args[1].startswith("-")) \
            else [str(BDZ), *args, "--store", self.store_url]

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        base = {k: v for k, v in os.environ.items() if not k.startswith(("BULDOZ_", "GIT_"))}
        for name in ("BULDOZ_FAKE_EXTENSION", "BULDOZ_PLAIN_OVERLAYS"):  # the extension-off run (step 17)
            if name in os.environ:
                base[name] = os.environ[name]
        return {**base, **(extra or {})}

    def bdz(self, *args: str, env: dict[str, str] | None = None, timeout: float = 180) -> Any:
        proc = subprocess.run(self.bdz_command(*args), cwd=self.tmp, env=self.env(env), capture_output=True,
                              text=True, timeout=timeout)
        proc.events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()] \
            if "--json" in args else []
        return proc


@pytest.fixture
def rc(tmp_path, fake_cloud) -> RC:  # noqa: F811 - fixture
    return RC(tmp_path, fake_cloud)
