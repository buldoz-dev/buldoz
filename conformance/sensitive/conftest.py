"""SC-* / MG-01 (07 § D, step 14): secrets, encrypted fields, keys, `full`
mode and migrations against the fake cloud.

The store keys are wrapped by a passphrase KEK by default (no provider needed
to inspect a store) or by the fake provider's KMS (`kms:fake.default@…`,
SC-10: decrypt rights per stack). Program: conformance/fixtures/secrets."""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, control, fake_cloud, fake_daemon, fake_overlay  # noqa: F401 - fixtures
from engine.conftest import CONFIG, INSTANCE, SECRETS, STACK

import adapter
from buldoz_fake.client import FakeCloudClient
from conftest import FIXTURES

BACKEND = "fake.default"
PASSWORD = SECRETS["env:DB_PASSWORD"]
TOKEN = "literal-token-0123456789"
CONFIG_KEYS = ("token", "owner", "with_open", "s_name", "with_sink", "with_lit", "with_cel", "region", "mode",
               "fn_name", "with_marked")
DERIVED = (f"postgres://app:{PASSWORD}@db", f"x-{PASSWORD}")


def passphrase_settings(mode: str = "fields") -> dict[str, Any]:
    from buldoz_engine.crypto import new_passphrase_kek

    return {"encryption": {"kek": new_passphrase_kek(), "passphrase": "correct horse battery staple",
                           "mode": mode}}


def kms_settings(mode: str = "fields", credentials: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"encryption": {"kek": f"kms:{BACKEND}@key/primary", "mode": mode,
                                          "backends": {BACKEND: {"kind": "fake", "config": dict(INSTANCE)}}}}
    if credentials:
        out["credentials"] = credentials
    return out


class Secrets:
    """The secrets program, one SQLite store, one fake cloud."""

    def __init__(self, tmp: Path, cloud_socket: str, control, settings: dict[str, Any],  # noqa: F811
                 program: str = "secrets", registry: Path = REGISTRY, plain_overlay: Path | None = None):
        self.tmp = tmp
        self.control = control
        self.registry = registry
        self.store_path = str(tmp / "state.db")
        self.program_dir = tmp / "prog"
        shutil.copytree(FIXTURES / program, self.program_dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.plans = tmp / "plans"
        self.providers = {"fake": {
            "command": [sys.executable, "-m", "buldoz_fake.provider"],
            "env": {"BULDOZ_FAKE_SOCKET": cloud_socket, "BULDOZ_FAKE_REGISTRY": str(registry),
                    "PATH": os.environ.get("PATH", "")},
        }}
        if plain_overlay is not None:  # the extension-off run (step 17): the overlay of this bundle
            self.providers["fake"]["plain_overlay"] = str(plain_overlay)
        self.settings = settings
        self.jobs = 0

    def config(self, **cfg: Any) -> dict[str, Any]:
        region = cfg.pop("region", None)
        out = {**CONFIG, **{k: str(v) for k, v in cfg.items()}}
        if region:
            out["fake:region"] = region
        return out

    def run(self, *, stack: str = STACK, settings: dict[str, Any] | None = None, secrets: Any = SECRETS,
            **kwargs: Any) -> dict[str, Any]:
        cfg = {k: kwargs.pop(k) for k in list(kwargs) if k in CONFIG_KEYS}
        return adapter.run(str(self.program_dir / "main.py"), stack=stack, store_path=self.store_path,
                           providers=self.providers, registries={"fake": str(self.registry)}, config=self.config(**cfg),
                           secrets=secrets, answers={"secrets": list(SECRETS)},
                           settings=dict(self.settings if settings is None else settings), **kwargs)

    # ------------------------------------------------------------------ processes

    def _job_path(self) -> str:
        self.jobs += 1
        return str(self.tmp / f"job{self.jobs}.json")

    def job(self, *, stack: str = STACK, settings: dict[str, Any] | None = None, no_secrets: bool = False,
            **cfg: Any) -> dict[str, Any]:
        return {"no_secrets": no_secrets, "program": str(self.program_dir / "main.py"), "stack": stack, "store": f"sqlite:{self.store_path}",
                "providers": self.providers, "registries": {"fake": str(self.registry)}, "config": self.config(**cfg),
                "secrets": SECRETS, "answers": {"secrets": list(SECRETS)},
                "settings": self.settings if settings is None else settings, "plan_dir": str(self.plans)}

    def command(self, command: str, job: dict[str, Any], *args: str) -> tuple[int, dict[str, Any], str]:
        return adapter.engine_command(command, job, self._job_path(), *args)

    # ------------------------------------------------------------------ inspection

    def state(self, stack: str = STACK) -> dict[str, dict[str, Any]]:
        return adapter.state(self.store_path, stack)

    def generated(self) -> str:
        """The plaintext of `s`'s generated secret, read from the fake cloud."""
        (obj,) = [o for o in self.control.control("objects", type="fake:Secretive")]
        return obj["all_properties"]["Secret"]

    def session(self, settings: dict[str, Any] | None = None, secrets: bool = True):
        from buldoz_engine.state_cmd import keys_session
        from buldoz_store.sqlite import SQLiteStore

        store = SQLiteStore.open(self.store_path)
        cm = keys_session(store, settings=self.settings if settings is None else settings,
                          providers=self.providers, secrets=secrets)

        class _Session:
            def __enter__(self_inner):
                return cm.__enter__()

            def __exit__(self_inner, *exc):
                try:
                    return cm.__exit__(*exc)
                finally:
                    store.close()

        return _Session()

    def store_bytes(self) -> bytes:
        """Every byte the SQLite store holds (database, WAL, journal files)."""
        out = b""
        for path in sorted(Path(self.store_path).parent.glob(Path(self.store_path).name + "*")):
            out += path.read_bytes()
        return out


def forms(plain: str) -> list[bytes]:
    """The encodings a plaintext could leak in (15 § Redaction)."""
    import base64
    import json
    import urllib.parse

    raw = plain.encode()
    return [raw, json.dumps(plain)[1:-1].encode(), urllib.parse.quote(plain, safe="").encode(),
            base64.b64encode(raw).rstrip(b"="), base64.urlsafe_b64encode(raw).rstrip(b"=")]


def leaks(blob: bytes | str, plains: list[str]) -> list[str]:
    data = blob.encode() if isinstance(blob, str) else blob
    return [p for p in plains for f in forms(p) if re.search(re.escape(f), data)]


@pytest.fixture
def sec(tmp_path, fake_cloud, control) -> Secrets:  # noqa: F811 - fixtures
    return Secrets(tmp_path, fake_cloud, control, passphrase_settings())


@pytest.fixture
def sec_kms(tmp_path, fake_cloud, control) -> Secrets:  # noqa: F811 - fixtures
    return Secrets(tmp_path, fake_cloud, control, kms_settings())


def nested_registry(tmp: Path) -> Path:
    """The fake bundle plus the test-only ``fake:Function`` (DX audit E1: a
    free-form map and a list echoed in clear by reads), built with the
    registry build tool. The fake cloud is driven by the same bundle."""
    root = tmp / "registry-nested"
    curated = root / "curated"
    shutil.copytree(REGISTRY / "types", curated)
    (curated / "normalizers").mkdir()
    shutil.copy(REGISTRY / "normalizers" / "vectors.json", curated / "normalizers" / "vectors.json")
    shutil.copy(FIXTURES / "secrets_nested" / "fake-function.json", curated / "fake-function.json")
    adapter.registry_build([("curated", str(curated))], ns="fake", version="2026.12.0-nested",
                           out_dir=str(root / "bundle"),
                           backend_defaults=adapter.fake_backend_defaults())
    return root / "bundle"


@pytest.fixture
def nested(tmp_path) -> Secrets:
    """The nested-secrets program (fixtures/secrets_nested), its own fake
    cloud serving the bundle with ``fake:Function``."""
    registry = nested_registry(tmp_path)
    overlay = fake_overlay(registry, tmp_path / "overlay-nested.json")  # the fake's lacks fake:Function
    with fake_daemon(registry) as sock, FakeCloudClient(sock) as client:
        yield Secrets(tmp_path, sock, client, passphrase_settings(), program="secrets_nested", registry=registry,
                      plain_overlay=overlay)
