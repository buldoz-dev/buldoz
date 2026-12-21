"""CF-02 against the fake provider: a fake cloud daemon on a private socket
and the provider launched through the go-plugin handshake (AutoMTLS on)."""

from __future__ import annotations

import contextlib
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
from buldoz_provider.contract_kit import Sample
from buldoz_provider.goplugin import launch

REGISTRY = Path(__file__).resolve().parents[2] / "docs" / "specs" / "m0" / "fake-registry"
INSTANCE = {"partition": "fake", "account": "111111111111", "region": "eu-west-3"}


# 20 § Purity contract: arguments each fake function is called with (FN-09),
# and out-of-range ones it must refuse deterministically.
FUNCTION_VECTORS = {
    "fake::concat": [["-", "a", "b"], [","], ["", "x", "y", "z"]],
    "fake::coalesce": [[None, "fallback"], ["value", "fallback"]],
    "fake::echo": [["s"], [7], [2.5], [True], [None], [[1, "x", None]], [{"k": {"n": [1, 2]}}]],
    "fake::parse_port": [["443"], ["65535"]],
    "fake::split": [[",", "a,b,,c"], ["--", "x"]],
}
FUNCTION_REFUSALS = {"fake::parse_port": [["0"], ["65536"], ["http"], [""]], "fake::split": [["", "abc"]]}


class FakeDriver:
    """Contract-kit driver for the fake provider: faults go through the daemon's control API."""

    backend_id = "fake.paris"
    config = INSTANCE
    store_id = "kitstore01"
    lag_s = 0.0  # the fake's lists are current unless a test sets control.list_lag

    def __init__(self, control: FakeCloudClient):
        self.control = control

    def samples(self) -> dict[str, Sample]:
        return {
            "tagged": Sample("fake:Tagged", lambda s: {"Name": f"kit-{s}", "Size": 2}, update={"Size": 5},
                             replace={"Name": "kit-renamed"}),
            "late_tag": Sample("fake:TaggedLate", lambda s: {"Description": f"late {s}"}),
            "derived": Sample("fake:Named", lambda s: {"Name": f"kit-{s}", "Target": "t1"}),
            "lro": Sample("fake:Slow", lambda s: {"Name": f"slow-{s}", "Capacity": 1}),
            "secret": Sample("fake:Secretive", lambda s: {"Owner": f"kit-{s}", "Password": "kit-password-0123456789"},
                             generated="Secret", write_only="Password"),
            "composite": Sample("fake:Composite", lambda s: {"Name": f"kit-{s}", "Locked": False,
                                                             "Versioning": "Enabled",
                                                             "Encryption": {"Algorithm": "AES256"}}),
        }

    def expected_identity(self) -> dict[str, str]:
        return {"partition": "fake", "account": "111111111111"}

    def injectable_classes(self) -> list[str]:
        return ["Transient", "Throttled", "AlreadyExists", "PreconditionFailed", "DependencyViolation",
                "OperationInProgress", "NotFound", "Invalid", "Forbidden", "QuotaExceeded", "Fatal"]

    def registry_entry(self, type_name: str) -> dict:
        """The type's entry (the kit resends a lost create only when it can be
        found again; ``check_permissions`` asks about its operations)."""
        from buldoz_core.registry import Bundle

        return Bundle.open(str(REGISTRY)).entry(type_name)

    def call_count(self) -> int:
        """Cloud calls made so far (18: the pure permissions RPCs make none)."""
        return len(self.control.control("calls"))

    def inject(self, op: str, type_name: str, error_class: str) -> str:
        code = f"Injected{error_class}"
        self.control.control("fail", op=op, type=type_name, times=1,
                             error={"class": error_class, "code": code, "message": f"injected {error_class}"})
        return code

    # -- functions (20 § Purity contract and kit checks, FN-09) ---------------------

    def function_entries(self) -> dict:
        """The fake's declared function entries (the bundle the engine builds from them)."""
        from buldoz_fake.functions import declared_functions

        return declared_functions()

    def function_vectors(self) -> dict:
        return FUNCTION_VECTORS

    def function_refusals(self) -> dict:
        return FUNCTION_REFUSALS

    @contextlib.contextmanager
    def fresh_channel(self):
        """A new fake provider process on the same cloud, asked nothing yet."""
        socket_dir = tempfile.mkdtemp(prefix="tff-", dir="/tmp")
        os.chmod(socket_dir, 0o700)
        client = launch([sys.executable, "-m", "buldoz_fake.provider"], auto_mtls=True, socket_dir=socket_dir,
                        env={**os.environ, "BULDOZ_FAKE_SOCKET": self.control.socket_path,
                             "BULDOZ_FAKE_REGISTRY": str(REGISTRY)})
        try:
            yield client.channel
        finally:
            client.shutdown()
            shutil.rmtree(socket_dir, ignore_errors=True)

    # -- PlainDriver (07 § Plain-provider mode) -----------------------------------

    def provider_config(self) -> dict:
        return dict(INSTANCE)

    def invalid_provider_config(self) -> dict:
        """A configuration the fake refuses (its attributes are required):
        every attribute null (plain_check_configure's refusal step)."""
        return dict.fromkeys(INSTANCE)

    def tf_type(self, type_name: str) -> str:
        from buldoz_fake.plain import tf_type_name

        return tf_type_name(type_name)

    def tags_config(self, type_name: str, tags: dict[str, str]) -> dict:
        return {"Tags": [{"Key": k, "Value": v} for k, v in sorted(tags.items())]}

    def identity_data_source(self) -> str:
        return "fake_caller_identity"


def fake_overlay(registry: Path, out: Path) -> Path:
    """The fake's plain-provider overlay for ``registry`` written at ``out``:
    a test serving its own bundle (another type, another tag format) passes it
    as the provider's ``plain_overlay`` for the extension-off run (step 17;
    the checked-in overlay is the fake registry's)."""
    from buldoz_fake.overlay import build, render
    from buldoz_fake.registry import FakeRegistry

    out.write_text(render(build(FakeRegistry(registry))), "utf-8")
    return out


@contextlib.contextmanager
def fake_daemon(registry: Path = REGISTRY):
    """A fresh daemon serving ``registry`` on a short private socket path (AF_UNIX limit ~108 bytes)."""
    sock_dir = Path(tempfile.mkdtemp(prefix="tfk-", dir="/tmp"))
    sock = sock_dir / "cloud.sock"
    proc = subprocess.Popen(
        [sys.executable, "-m", "buldoz_fake.daemon", "--socket", str(sock), "--registry", str(registry)],
        stderr=subprocess.PIPE,
    )
    try:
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
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        shutil.rmtree(sock_dir, ignore_errors=True)


@pytest.fixture
def fake_cloud():
    with fake_daemon() as sock:
        yield sock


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
