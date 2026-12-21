"""WP-02…07, WP-09 (07 § Plain-provider mode): the engine against the fake
provider with its extension off — a plain Terraform provider reached through
the tfplugin fallback layer (step 17) with the fake's plain-provider overlay."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest
from backend.conftest import REGISTRY, control, fake_cloud  # noqa: F401 - fixtures
from crash.conftest import Crash
from engine.conftest import PROGRAMS, Engine

import buldoz_fake
from buldoz_engine.backend import BackendClient

OVERLAY = Path(buldoz_fake.__file__).parent / "overlays" / "fake.json"
INSTANCE = {"partition": "fake", "account": "111111111111", "region": "eu-west-3"}
BACKEND = "fake.paris"
# Every RPC a plain provider can receive from the fallback layer (05 § Operation mapping).
TFPLUGIN_RPCS = {"GetMetadata", "GetProviderSchema", "GetSchema", "GetResourceIdentitySchemas",
                 "ConfigureProvider", "Configure", "ReadResource", "PlanResourceChange", "ApplyResourceChange",
                 "ImportResourceState", "ListResource", "ReadDataSource", "GetFunctions", "CallFunction"}
MARKERS = {"buldoz:managed-by": "plainstore", "buldoz:stack": "dev", "buldoz:address": "res"}


def provider_env(cloud_socket: str) -> dict[str, str]:
    return {**os.environ, "BULDOZ_FAKE_SOCKET": cloud_socket, "BULDOZ_FAKE_REGISTRY": str(REGISTRY)}


def plain_providers(cloud_socket: str) -> dict:
    return {"fake": {"command": [sys.executable, "-m", "buldoz_fake.provider"], "env": provider_env(cloud_socket),
                     "plain_overlay": str(OVERLAY)}}


@pytest.fixture
def plain_cloud(fake_cloud, control):  # noqa: F811 - fixtures
    """The fake cloud with the provider's extension off: Describe → UNIMPLEMENTED."""
    control.control("extension", on=False)
    return fake_cloud


@pytest.fixture
def client(plain_cloud):
    c = BackendClient("fake", [sys.executable, "-m", "buldoz_fake.provider"], env=provider_env(plain_cloud),
                      plain_overlay=OVERLAY).start()
    yield c
    c.close()


@pytest.fixture
def engine(tmp_path, plain_cloud) -> Engine:
    program_dir = tmp_path / "prog"
    shutil.copytree(PROGRAMS, program_dir, ignore=shutil.ignore_patterns("__pycache__"))
    e = Engine(program_dir, tmp_path / "state.db", plain_cloud)
    e.providers = plain_providers(plain_cloud)
    return e


@pytest.fixture
def crash(tmp_path, plain_cloud, control) -> Crash:  # noqa: F811 - fixtures
    harness = Crash(tmp_path, plain_cloud, control)
    harness.providers = plain_providers(plain_cloud)
    harness.converge(kind="none")
    return harness
