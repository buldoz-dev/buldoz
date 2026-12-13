"""M2 conformance (docs/plan/m2-aws.md): the native AWS provider against Floci.

Skipped unless ``BULDOZ_TEST_FLOCI_ENDPOINT`` names a running Floci, e.g.::

    podman run -d --name buldoz-floci -p 127.0.0.1:19566:4566 docker.io/floci/floci:2.6.0
    BULDOZ_TEST_FLOCI_ENDPOINT=http://127.0.0.1:19566 uv run pytest conformance/aws

The provider never sees the developer's AWS configuration: profiles, config
and credential files are masked, and the credentials are Floci's dummy ones,
so these tests cannot reach a real account.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import pytest

import adapter
from buldoz_plugin.contract_kit import Sample
from buldoz_plugin.goplugin import launch
from conftest import FIXTURES

ENDPOINT = os.environ.get("BULDOZ_TEST_FLOCI_ENDPOINT", "")
BUNDLE = Path(__file__).resolve().parents[2] / "packages" / "buldoz-aws" / "src" / "buldoz_aws" / "bundle"
ACCOUNT = "000000000000"  # Floci's default account for non-IAM access keys
REGION = "eu-west-3"
INSTANCE = {"partition": "aws", "account": ACCOUNT, "region": REGION}

def _require_local_endpoint() -> None:
    # Without an endpoint, botocore would talk to real AWS: refuse rather than rely on skips.
    if not ENDPOINT.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
        raise RuntimeError(f"BULDOZ_TEST_FLOCI_ENDPOINT must be a local Floci URL, got {ENDPOINT!r}")


@pytest.fixture(autouse=True)
def _floci_required():
    # A module-level ``pytestmark`` in a conftest applies to the conftest only, not to
    # the test modules beside it; an autouse fixture covers every test in this directory.
    if not ENDPOINT:
        pytest.skip("BULDOZ_TEST_FLOCI_ENDPOINT not set (Floci not running)")


def aws_env() -> dict[str, str]:
    """Provider environment: Floci endpoint and dummy keys, the host's AWS setup masked."""
    _require_local_endpoint()
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_ENDPOINT_URL=ENDPOINT, AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test",
               AWS_DEFAULT_REGION=REGION, AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
               AWS_EC2_METADATA_DISABLED="true")
    return env


def botocore_client(service: str, region: str = REGION) -> Any:
    """A botocore client on Floci for out-of-band changes (drift) and checks."""
    import botocore.session
    from botocore.config import Config

    _require_local_endpoint()
    session = botocore.session.Session()
    session.set_credentials("test", "test")
    return session.create_client(service, region_name=region, endpoint_url=ENDPOINT,
                                 config=Config(s3={"addressing_style": "path"}, retries={"total_max_attempts": 2}))


class AwsDriver:
    """Contract-kit driver for the AWS provider. No fault injection on a real
    endpoint: error classes are checked from real failures (test_errors.py)."""

    backend_id = "aws.paris"
    config = INSTANCE
    store_id = "kitstore01"

    def __init__(self) -> None:
        self.suffix = uuid.uuid4().hex[:6]

    def samples(self) -> dict[str, Sample]:
        # Floci keeps its state across tests and runs (like a real account): every name
        # carries a suffix unique to this driver (one per test), or a fixed sample name
        # such as "kit-b" would hit the object an earlier test left behind.
        run = self.suffix
        return {
            "tagged": Sample("aws:AWS::SQS::Queue", lambda s: {"QueueName": f"kit-{run}-{s}", "VisibilityTimeout": 30},
                             update={"VisibilityTimeout": 60}, replace={"QueueName": f"kit-{run}-renamed"}),
            "derived": Sample("aws:AWS::S3::Bucket", lambda s: {"BucketName": f"kit-{run}-{s}"}),
            "composite": Sample("aws:AWS::S3::Bucket", lambda s: {
                "BucketName": f"kit-comp-{run}-{s}", "VersioningConfiguration": {"Status": "Enabled"}}),
        }

    def expected_identity(self) -> dict[str, str]:
        return {"partition": "aws", "account": ACCOUNT}

    def injectable_classes(self) -> list[str]:
        return []

    def inject(self, op: str, type_name: str, error_class: str) -> str | None:
        raise AssertionError("no fault injection against a real endpoint (M3 adds the fault proxy)")

    # -- PlainDriver ---------------------------------------------------------------
    def provider_config(self) -> dict:
        return dict(INSTANCE)

    def tf_type(self, type_name: str) -> str:
        from buldoz_aws.provider import tf_name
        return tf_name(type_name)

    def tags_config(self, type_name: str, tags: dict[str, str]) -> dict:
        return {"Tags": [{"Key": k, "Value": v} for k, v in sorted(tags.items())]}

    def identity_data_source(self) -> str:
        return "aws_caller_identity"


@pytest.fixture
def provider():
    """The AWS provider launched like the engine does: go-plugin handshake, AutoMTLS."""
    socket_dir = tempfile.mkdtemp(prefix="tap-", dir="/tmp")
    os.chmod(socket_dir, 0o700)
    client = launch([sys.executable, "-m", "buldoz_aws.provider"], env=aws_env(), auto_mtls=True,
                    socket_dir=socket_dir)
    yield client
    client.shutdown()
    shutil.rmtree(socket_dir, ignore_errors=True)


@pytest.fixture
def driver() -> AwsDriver:
    return AwsDriver()


class AwsEngine:
    """Runs conformance/fixtures/aws programs against one SQLite store and Floci."""

    def __init__(self, tmp: Path, run_id: str, stack: str = "net"):
        self.program_dir = tmp / "prog"
        shutil.copytree(FIXTURES / "aws", self.program_dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.store_path = str(tmp / "state.db")
        self.stack = stack
        self.run_id = run_id
        self.providers = {"aws": {"command": [sys.executable, "-m", "buldoz_aws.provider"], "env": aws_env()}}

    def config(self, **config: Any) -> dict[str, Any]:
        return {"aws:region": REGION, "aws:account": ACCOUNT, "run": self.run_id, **config}

    def run(self, program: str = "network.py", *, plan_only: bool = False, strict: bool = False,
            refresh: str = "auto", settings: dict[str, Any] | None = None, **config: Any) -> dict[str, Any]:
        return adapter.run(
            str(self.program_dir / program), stack=self.stack, store_path=self.store_path, providers=self.providers,
            registries={"aws": str(BUNDLE)}, project="m2", config=self.config(**config),
            plan_only=plan_only, strict=strict, refresh=refresh, settings=settings)

    def rebuild(self, program: str | None = "network.py", **kwargs: Any) -> dict[str, Any]:
        """13 `state rebuild` (step 13) against Floci, into this engine's store."""
        return adapter.rebuild(
            str(self.program_dir / program) if program else None, stack=self.stack, store_path=self.store_path,
            providers=self.providers, registries={"aws": str(BUNDLE)}, project="m2", config=self.config(), **kwargs)

    def state(self, include_gone: bool = False) -> dict[str, dict[str, Any]]:
        """Row data by address (``observed``, ``identifier``, ``pid``, …)."""
        return {a: r["data"] for a, r in adapter.state(self.store_path, self.stack, include_gone).items()}


@pytest.fixture
def aws_engine(tmp_path) -> AwsEngine:
    return AwsEngine(tmp_path, uuid.uuid4().hex[:8])


# -- M3: the fault proxy in front of Floci (docs/plan/m3-cloudcontrol-faults.md) -------------


@pytest.fixture
def fault_proxy(tmp_path):
    """``buldoz_faultproxy`` as its own process in front of Floci; yields a
    ``FaultClient`` (``.url`` is the endpoint to give the provider)."""
    import subprocess
    import time

    from buldoz_faultproxy import FaultClient

    _require_local_endpoint()
    port_file = tmp_path / "proxy.url"
    proc = subprocess.Popen([sys.executable, "-I", "-m", "buldoz_faultproxy", "--upstream", ENDPOINT,
                             "--port-file", str(port_file)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 15
    while not port_file.exists():
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            raise RuntimeError(f"fault proxy did not start: {proc.communicate()[1].decode()[-2000:]}")
        time.sleep(0.02)
    client = FaultClient(port_file.read_text())
    yield client
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()


class FaultEngine(AwsEngine):
    """``AwsEngine`` whose provider talks to Floci through the fault proxy."""

    program = "faults.py"

    def __init__(self, tmp: Path, run_id: str, proxy: Any):
        super().__init__(tmp, run_id, stack="faults")
        self.tmp = tmp
        self.proxy = proxy
        self.bundle = BUNDLE
        self.jobs = 0
        self._set_providers()

    def _set_providers(self) -> None:
        env = {**aws_env(), "AWS_ENDPOINT_URL": self.proxy.url, "BULDOZ_AWS_REGISTRY": str(self.bundle)}
        self.providers = {"aws": {"command": [sys.executable, "-m", "buldoz_aws.provider"], "env": env}}

    def use_bundle(self, bundle: Path) -> None:
        """Run with another registry bundle (engine and provider alike)."""
        self.bundle = bundle
        self._set_providers()

    def run(self, program: str = "faults.py", *, plan_only: bool = False, strict: bool = False,  # type: ignore[override]
            refresh: str = "auto", settings: dict[str, Any] | None = None, **config: Any) -> dict[str, Any]:
        return adapter.run(
            str(self.program_dir / program), stack=self.stack, store_path=self.store_path, providers=self.providers,
            registries={"aws": str(self.bundle)}, project="m2", config=self.config(**config),
            plan_only=plan_only, strict=strict, refresh=refresh, settings=settings)

    def recover(self, **config: Any) -> dict[str, Any]:
        return adapter.run(
            str(self.program_dir / self.program), stack=self.stack, store_path=self.store_path,
            providers=self.providers, registries={"aws": str(self.bundle)}, project="m2",
            config=self.config(**config), recover_only=True)["recovery"]

    def job(self, settings: dict[str, Any] | None = None, **config: Any) -> dict[str, Any]:
        """A job for ``adapter.engine_process`` (the engine as its own process, SIGKILL-able)."""
        return {"program": str(self.program_dir / self.program), "stack": self.stack,
                "store": f"sqlite:{self.store_path}", "providers": self.providers,
                "registries": {"aws": str(self.bundle)}, "project": "m2", "config": self.config(**config),
                "settings": settings or {}}

    def open_entries(self) -> list[dict[str, Any]]:
        return adapter.store_info(self.store_path, self.stack)["open_journal"]


@pytest.fixture
def fault_engine(tmp_path, fault_proxy) -> FaultEngine:
    return FaultEngine(tmp_path, uuid.uuid4().hex[:8], fault_proxy)
