"""WP-08 (07 § WP): OpenTofu itself drives the fake provider's plain tfplugin6
surface — create → no-op plan → in-place update → destroy — with cty msgpack
values, real unknowns and Terraform core's consistency checks.

Setup: the pinned OpenTofu release (``buldoz_provider.tools.opentofu``,
SHA-256 checked) with a CLI config whose ``dev_overrides`` point
``buldoz.dev/test/fake`` at a directory holding ``terraform-provider-fake``,
a launcher script that runs ``python -m buldoz_fake.provider`` against this
test's fake cloud daemon. No ``tofu init`` and no registry: dev overrides skip
installation. Needs network the first time (download): set
BULDOZ_TEST_REAL_PROVIDERS=1 (CI does)."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

from buldoz_fake.client import CloudError, FakeCloudClient

REGISTRY = Path(__file__).resolve().parents[2] / "docs" / "specs" / "m0" / "fake-registry"
INSTANCE = {"partition": "fake", "account": "111111111111", "region": "eu-west-3"}  # as conftest's FakeDriver
pytestmark = pytest.mark.skipif(
    os.environ.get("BULDOZ_TEST_REAL_PROVIDERS") != "1", reason="BULDOZ_TEST_REAL_PROVIDERS!=1 (needs network)"
)

SOURCE = "buldoz.dev/test/fake"

MAIN_TF = """
terraform {
  required_providers {
    fake = { source = "%(source)s" }
  }
}

provider "fake" {
  account = "%(account)s"
  region  = "%(region)s"
}

variable "size" { type = number }

resource "fake_tagged" "wp08" {
  Name = "%(name)s"
  Size = var.size
  Tags = [{ Key = "suite", Value = "wp08" }]
}

output "id" { value = fake_tagged.wp08.Id }
"""


@pytest.fixture(scope="module")
def tofu() -> Path:
    from buldoz_provider.tools import opentofu

    return opentofu()


@pytest.fixture
def workspace(tmp_path, fake_cloud):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    launcher = plugins / "terraform-provider-fake"
    launcher.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        export BULDOZ_FAKE_SOCKET={shlex.quote(fake_cloud)}
        export BULDOZ_FAKE_REGISTRY={shlex.quote(str(REGISTRY))}
        exec {shlex.quote(sys.executable)} -m buldoz_fake.provider "$@"
        """))
    launcher.chmod(0o755)
    cli_config = tmp_path / "cli.tfrc"
    cli_config.write_text(
        "provider_installation {\n"
        f"  dev_overrides {{\n    {json.dumps(SOURCE)} = {json.dumps(str(plugins))}\n  }}\n"
        "  direct {}\n}\n"
    )
    work = tmp_path / "work"
    work.mkdir()
    name = f"wp08-{uuid.uuid4().hex[:8]}"
    (work / "main.tf").write_text(MAIN_TF % {"source": SOURCE, "name": name, **INSTANCE})
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("TF_", "TOFU_"))},
        "TF_CLI_CONFIG_FILE": str(cli_config),
        "TF_DATA_DIR": str(tmp_path / "data"),
        "TF_IN_AUTOMATION": "1",
        "CHECKPOINT_DISABLE": "1",
        "TF_PLUGIN_CACHE_DIR": "",
    }
    return work, env, name


def _run(tofu: Path, workspace, *args: str, ok=(0,)) -> subprocess.CompletedProcess:
    work, env, _ = workspace
    done = subprocess.run([str(tofu), *args, "-input=false", "-no-color"], cwd=work, env=env,
                          capture_output=True, text=True, timeout=300)
    assert done.returncode in ok, f"tofu {args[0]} exited {done.returncode}:\n{done.stdout}\n{done.stderr}"
    return done


def _state(tofu: Path, workspace) -> dict:
    work, env, _ = workspace
    shown = subprocess.run([str(tofu), "show", "-json", "-no-color"], cwd=work, env=env,
                           capture_output=True, text=True, timeout=120, check=True)
    resources = json.loads(shown.stdout).get("values", {}).get("root_module", {}).get("resources", [])
    return {r["address"]: r["values"] for r in resources}


def test_wp08_opentofu_drives_the_fake_provider(tofu, workspace, fake_cloud):
    _, _, name = workspace
    created = _run(tofu, workspace, "apply", "-auto-approve", "-var", "size=2")
    assert "Resources: 1 added, 0 changed, 0 destroyed" in created.stdout
    assert "Id       = (known after apply)" in created.stdout  # a real cty unknown in the plan
    state = _state(tofu, workspace)["fake_tagged.wp08"]
    assert state["Name"] == name and state["Size"] == 2 and state["Mode"] == "safe"  # Mode: provider default
    assert state["Tags"] == [{"Key": "suite", "Value": "wp08"}]
    assert state["Id"] and state["Arn"] and state["Endpoint"]
    resource_id = state["Id"]
    with FakeCloudClient(fake_cloud) as cloud:
        view = cloud.cloud("read", instance=INSTANCE, type="fake:Tagged", identifier={"Id": resource_id})
    assert view["properties"]["Size"] == 2

    # No-op: refresh (ReadResource + UpgradeResourceState of the stored cty JSON) and an empty plan.
    _run(tofu, workspace, "plan", "-detailed-exitcode", "-var", "size=2", ok=(0,))

    updated = _run(tofu, workspace, "apply", "-auto-approve", "-var", "size=5")
    assert "Resources: 0 added, 1 changed, 0 destroyed" in updated.stdout
    assert "Endpoint = " in updated.stdout and "(known after apply)" in updated.stdout  # provider_computed
    state = _state(tofu, workspace)["fake_tagged.wp08"]
    assert state["Size"] == 5 and state["Id"] == resource_id  # in place, not replaced
    with FakeCloudClient(fake_cloud) as cloud:
        view = cloud.cloud("read", instance=INSTANCE, type="fake:Tagged", identifier={"Id": resource_id})
    assert view["properties"]["Size"] == 5

    _run(tofu, workspace, "plan", "-detailed-exitcode", "-var", "size=5", ok=(0,))

    destroyed = _run(tofu, workspace, "destroy", "-auto-approve", "-var", "size=5")
    assert "Resources: 1 destroyed" in destroyed.stdout
    assert _state(tofu, workspace) == {}
    with FakeCloudClient(fake_cloud) as cloud, pytest.raises(CloudError) as gone:
        cloud.cloud("read", instance=INSTANCE, type="fake:Tagged", identifier={"Id": resource_id})
    assert gone.value.error_class == "NotFound"
