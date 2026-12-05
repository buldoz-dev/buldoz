"""CF-02 against the fake provider: a fake cloud daemon on a private socket
and the provider launched through the go-plugin handshake (AutoMTLS on)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from buldoz_fake.client import FakeCloudClient
from buldoz_plugin.contract_kit import Sample
from buldoz_plugin.goplugin import launch

REGISTRY = Path(__file__).resolve().parents[2] / "docs" / "specs" / "m0" / "fake-registry"
INSTANCE = {"partition": "fake", "account": "111111111111", "region": "eu-west-3"}


class FakeDriver:
    """Contract-kit driver for the fake provider: faults go through the daemon's control API."""

    backend_id = "fake.paris"
    config = INSTANCE
    store_id = "kitstore01"

    def __init__(self, control: FakeCloudClient):
        self.control = control

    def samples(self) -> dict[str, Sample]:
        return {
            "tagged": Sample("fake:Tagged", lambda s: {"Name": f"kit-{s}", "Size": 2}, update={"Size": 5}),
            "late_tag": Sample("fake:TaggedLate", lambda s: {"Description": f"late {s}"}),
            "derived": Sample("fake:Named", lambda s: {"Name": f"kit-{s}", "Target": "t1"}),
            "lro": Sample("fake:Slow", lambda s: {"Name": f"slow-{s}", "Capacity": 1}),
            "secret": Sample("fake:Secretive", lambda s: {"Owner": f"kit-{s}", "Password": "kit-password-0123456789"},
                             generated="Secret"),
        }

    def expected_identity(self) -> dict[str, str]:
        return {"partition": "fake", "account": "111111111111"}

    def injectable_classes(self) -> list[str]:
        return ["Transient", "Throttled", "AlreadyExists", "PreconditionFailed", "DependencyViolation",
                "OperationInProgress", "NotFound", "Invalid", "Forbidden", "QuotaExceeded", "Fatal"]

    def inject(self, op: str, type_name: str, error_class: str) -> None:
        self.control.control("fail", op=op, type=type_name, error=error_class, times=1)


@pytest.fixture
def fake_cloud():
    """A fresh daemon on a short private socket path (AF_UNIX limit ~108 bytes)."""
    sock_dir = Path(tempfile.mkdtemp(prefix="tfk-", dir="/tmp"))
    sock = sock_dir / "cloud.sock"
    proc = subprocess.Popen(
        [sys.executable, "-m", "buldoz_fake.daemon", "--socket", str(sock), "--registry", str(REGISTRY)],
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 10
    while True:
        assert proc.poll() is None, proc.stderr.read().decode()
        assert time.monotonic() < deadline, "fake cloud daemon did not start"
        try:
            FakeCloudClient(str(sock), timeout=5).close()
            break
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(0.02)
    yield str(sock)
    proc.terminate()
    proc.wait(timeout=10)
    shutil.rmtree(sock_dir, ignore_errors=True)


@pytest.fixture
def provider(fake_cloud):
    """The fake provider, launched like the engine will: go-plugin handshake with AutoMTLS."""
    socket_dir = tempfile.mkdtemp(prefix="tfp-", dir="/tmp")
    os.chmod(socket_dir, 0o700)
    client = launch(
        [sys.executable, "-m", "buldoz_fake.provider"],
        env={**os.environ, "BULDOZ_FAKE_SOCKET": fake_cloud, "BULDOZ_FAKE_REGISTRY": str(REGISTRY)},
        auto_mtls=True,
        socket_dir=socket_dir,
    )
    yield client
    client.shutdown()
    shutil.rmtree(socket_dir, ignore_errors=True)


@pytest.fixture
def control(fake_cloud):
    with FakeCloudClient(fake_cloud) as client:
        yield client


@pytest.fixture
def driver(control) -> FakeDriver:
    return FakeDriver(control)


@pytest.fixture
def unique() -> str:
    return uuid.uuid4().hex[:8]
