"""The same types through the whole engine: a project (buldoz.toml + a
Python program) run with the real `bdz` CLI against floci-gcp / floci-az:
plan, apply, drift made out of band, plan (drift seen), apply (reverted),
an update, rebuild from the cloud into an empty store (with the program,
then --no-program), destroy. Timings and outcomes in results/cli-<cloud>.json,
each command's output in out/cli-<cloud>/logs/.

    uv run python probes/multicloud/cli.py gcp|azure

Credentials are ambient (10): the provider reads its own environment
(`pass_env`), the overlay hands it none.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lifecycle import AZ_EP, GCP_EP, RG, SUB, TENANT, rest  # noqa: E402

HERE = Path(__file__).resolve().parent
BDZ = Path(sys.executable).parent / "bdz"

GCP_PROGRAM = '''from buldoz import Config, group
from buldoz.providers import tfgoogle as g

config = Config()
v = config.get("v") or "1"
# the front-end's default provider reads only <ns>:region/<ns>:account (AWS-shaped): declare it
g.Provider("default", project="bdz-probe", region="europe-west1")
net = g.google_compute_network("net", name="bdz-cli-net", auto_create_subnetworks=False)
with group("network"):
    g.google_compute_subnetwork("subnet", name="bdz-cli-sub", network=net.id, ip_cidr_range="10.30.0.0/24",
                                region="europe-west1")
    g.google_compute_firewall("fw", name="bdz-cli-fw", network=net.id,
                              source_ranges=["10.0.0.0/8"] if v == "1" else ["10.0.0.0/8", "172.16.0.0/12"],
                              allow=[{"protocol": "tcp", "ports": ["22"]}])
g.google_storage_bucket("logs", name="bdz-cli-bucket", location="EU", force_destroy=True,
                        labels={"team": "infra" if v == "1" else "platform"})
'''

AZ_PROGRAM = '''from buldoz import Config, group
from buldoz.providers import tfazurerm as az

config = Config()
v = config.get("v") or "1"
# the front-end's default provider reads only <ns>:region/<ns>:account (AWS-shaped): declare it
az.Provider("default", subscription_id="%(sub)s", tenant_id="%(tenant)s")
rg = az.azurerm_resource_group("rg", name="%(rg)s", location="westeurope", tags={"team": "infra"})
with group("network"):
    vnet = az.azurerm_virtual_network("vnet", name="bdz-cli-vnet", resource_group_name=rg.name,
                                      location="westeurope", address_space=["10.40.0.0/16"])
    az.azurerm_subnet("subnet", name="bdz-cli-sub", resource_group_name=rg.name,
                      virtual_network_name=vnet.name, address_prefixes=["10.40.1.0/24"])
    az.azurerm_network_security_group("nsg", name="bdz-cli-nsg", resource_group_name=rg.name,
                                      location="westeurope", tags={"v": v})
''' % {"rg": RG + "-cli", "sub": SUB, "tenant": TENANT}


def project(which: str) -> tuple[Path, dict, callable]:
    root = HERE / "out" / f"cli-{which}"
    if root.exists():
        shutil.rmtree(root)
    (root / "logs").mkdir(parents=True)
    kind = "tfgoogle" if which == "gcp" else "tfazurerm"
    overlay = json.loads((HERE / "overlays" / f"{kind}.json").read_text())
    # ambient credentials: the provider's own environment
    overlay["provider_config"] = {k: v for k, v in overlay["provider_config"].items()
                                  if not (isinstance(v, str) and v.startswith("credentials"))}
    (root / f"{kind}.json").write_text(json.dumps(overlay, indent=1))
    bundle = HERE / "out" / kind / "bundle"
    if which == "gcp":
        toml = f'''[project]
name = "probe"
entry = "main.py"
stack = "probe-gcp"

[config]
"tfgoogle:project" = "bdz-probe"
"tfgoogle:region" = "europe-west1"

[store]
url = "sqlite:.buldoz/state.db"

[registries]
tfgoogle = {{ path = "{bundle}" }}

[providers]
tfgoogle = {{ source = "registry.opentofu.org/hashicorp/google", version = "8.12.0", plain_overlay = "{root}/tfgoogle.json", env = {{ GOOGLE_OAUTH_ACCESS_TOKEN = "fake" }} }}
'''
        (root / "main.py").write_text(GCP_PROGRAM)
        comp = f"{GCP_EP}/compute/v1/projects/bdz-probe"

        def drift() -> None:
            rest("PATCH", f"{comp}/global/firewalls/bdz-cli-fw", {"sourceRanges": ["0.0.0.0/0"]})
            rest("PATCH", f"{GCP_EP}/storage/v1/b/bdz-cli-bucket", {"labels": {"team": "hacked", "foreign": "x"}})
    else:
        ca = HERE / "out" / "ca-bundle.pem"
        toml = f'''[project]
name = "probe"
entry = "main.py"
stack = "probe-azure"

[config]
"tfazurerm:subscription_id" = "{SUB}"
"tfazurerm:tenant_id" = "{TENANT}"

[store]
url = "sqlite:.buldoz/state.db"

[registries]
tfazurerm = {{ path = "{bundle}" }}

[providers]
tfazurerm = {{ source = "registry.opentofu.org/hashicorp/azurerm", version = "5.16.0", plain_overlay = "{root}/tfazurerm.json", env = {{ SSL_CERT_FILE = "{ca}", ARM_CLIENT_ID = "11111111-1111-1111-1111-111111111111", ARM_CLIENT_SECRET = "floci-az-dev-secret" }} }}
'''
        (root / "main.py").write_text(AZ_PROGRAM)
        arm = f"{AZ_EP}/subscriptions/{SUB}/resourceGroups/{RG}-cli/providers/Microsoft.Network"

        def drift() -> None:
            rest("PATCH", f"{arm}/networkSecurityGroups/bdz-cli-nsg?api-version=2024-05-01",
                 {"tags": {"v": "hacked", "foreign": "x"}}, str(ca))
            rest("PATCH", f"{AZ_EP}/subscriptions/{SUB}/resourceGroups/{RG}-cli?api-version=2021-04-01",
                 {"tags": {"team": "hacked"}}, str(ca))
    (root / "buldoz.toml").write_text(toml)
    return root, {}, drift


def main(which: str) -> None:
    root, _, drift = project(which)
    env = {k: v for k, v in os.environ.items() if not k.startswith("BULDOZ_")}
    env["BULDOZ_PASSPHRASE"] = "probe-passphrase-not-secret"
    # a [providers] entry's plain_overlay is dropped by config.providers() (engine gap): the directory variable
    env["BULDOZ_PLAIN_OVERLAYS"] = str(root)
    steps = []

    def bdz(label: str, *args: str) -> subprocess.CompletedProcess:
        t0 = time.perf_counter()
        proc = subprocess.run([str(BDZ), "-C", str(root), *args], env=env, capture_output=True, text=True,
                              timeout=900)
        ms = round((time.perf_counter() - t0) * 1000)
        (root / "logs" / f"{len(steps):02d}-{label}.txt").write_text(
            f"$ bdz {' '.join(args)}\nexit {proc.returncode}\n--- stdout\n{proc.stdout}\n--- stderr\n{proc.stderr}")
        tail = (proc.stdout + proc.stderr).strip().splitlines()[-12:]
        steps.append({"step": label, "args": list(args), "exit": proc.returncode, "ms": ms, "tail": tail})
        print(f"{'ok ' if proc.returncode == 0 else 'ERR'} {ms:>8} ms  {label:28} exit {proc.returncode}")
        for line in tail:
            print("      " + line[:220])
        return proc

    init = bdz("state init", "state", "init")
    store_id = init.stdout.split("store id ")[-1].strip(" )\n")
    bdz("plan (create)", "plan")
    bdz("apply (create)", "apply", "--yes")
    bdz("plan (no change)", "plan")
    t0 = time.perf_counter()
    try:
        drift()
        steps.append({"step": "drift (emulator REST)", "exit": 0, "ms": round((time.perf_counter() - t0) * 1000)})
    except Exception as exc:  # noqa: BLE001
        steps.append({"step": "drift (emulator REST)", "exit": 1, "error": str(exc)})
    bdz("plan (after drift)", "plan")
    bdz("apply (revert drift)", "apply", "--yes")
    bdz("apply v=2 (update)", "apply", "--yes", "-c", "v=2")
    # rebuild into an empty store: with the program, then from markers only
    shutil.copy(root / ".buldoz" / "state.db", root / "logs" / "state-before-rebuild.db")
    for f in (root / ".buldoz").glob("state.db*"):
        f.unlink()
    bdz("state init (empty, same id)", "state", "init", "--store-id", store_id)
    bdz("rebuild (program)", "state", "rebuild", "-c", "v=2")
    bdz("state list (rebuilt)", "state", "list")
    bdz("plan after rebuild", "plan", "-c", "v=2")
    for f in (root / ".buldoz").glob("state.db*"):
        f.unlink()
    bdz("state init (empty 2)", "state", "init", "--store-id", store_id)
    bdz("rebuild --no-program", "state", "rebuild", "--no-program")
    bdz("state list (no-program)", "state", "list")
    # back to the full state for the destroy
    for f in (root / ".buldoz").glob("state.db*"):
        f.unlink()
    shutil.copy(root / "logs" / "state-before-rebuild.db", root / ".buldoz" / "state.db")
    bdz("destroy", "destroy", "--yes", "-c", "v=2")
    out = HERE / "results" / f"cli-{which}.json"
    out.write_text(json.dumps(steps, indent=1) + "\n", "utf-8")


if __name__ == "__main__":
    main(sys.argv[1])
