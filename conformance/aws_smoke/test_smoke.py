"""AWS smoke test, local runs only: the engine drives the native AWS provider
(buldoz-dev/buldoz-aws, installed by hand) against Floci — create, empty plan,
update, destroy of one SQS queue. Not in CI: this repository never depends on a
provider; the thorough AWS suite lives in buldoz-aws.

Skipped unless ``buldoz_aws`` is installed and ``BULDOZ_TEST_FLOCI_ENDPOINT``
names a local Floci (README § Providers)."""

from __future__ import annotations

import os
import shutil
import sys
import uuid
from pathlib import Path

import pytest

import adapter

ENDPOINT = os.environ.get("BULDOZ_TEST_FLOCI_ENDPOINT", "")
ACCOUNT = "000000000000"  # Floci's default account
REGION = "eu-west-3"

aws_provider = pytest.importorskip("buldoz_aws.provider", reason="buldoz-aws not installed (README § Providers)")
pytestmark = pytest.mark.skipif(not ENDPOINT, reason="BULDOZ_TEST_FLOCI_ENDPOINT not set (Floci not running)")


def _env() -> dict[str, str]:
    # Without a local endpoint botocore would reach real AWS: refuse rather than rely on skips.
    if not ENDPOINT.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
        raise RuntimeError(f"BULDOZ_TEST_FLOCI_ENDPOINT must be a local Floci URL, got {ENDPOINT!r}")
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_ENDPOINT_URL=ENDPOINT, AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test",
               AWS_DEFAULT_REGION=REGION, AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
               AWS_EC2_METADATA_DISABLED="true")
    return env


def test_sqs_create_noop_update_destroy(tmp_path: Path):
    program = tmp_path / "sqs_queue.py"
    shutil.copy(Path(__file__).resolve().parents[1] / "fixtures" / "aws_smoke" / "sqs_queue.py", program)
    run_id = uuid.uuid4().hex[:8]
    providers = {"aws": {"command": [sys.executable, "-m", "buldoz_aws.provider"], "env": _env()}}

    def run(case: str) -> dict:
        return adapter.run(str(program), stack="smoke", store_path=str(tmp_path / "state.db"), providers=providers,
                           registries={"aws": str(aws_provider.BUNDLE)}, project="smoke",
                           config={"aws:region": REGION, "aws:account": ACCOUNT, "run": run_id, "case": case})

    def kinds(result: dict) -> list[str]:
        assert result["status"] == "finished", result["message"]
        return [a["kind"] for a in result["actions"]]

    assert kinds(run("base")) == ["create"]
    assert kinds(run("base")) == []
    assert kinds(run("update")) == ["update"]
    assert kinds(run("empty")) == ["delete"]
    assert adapter.state(str(tmp_path / "state.db"), "smoke", include_gone=False) == {}
