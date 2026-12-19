"""Lifecycle of the probe types through the engine's plain path
(``BackendClient`` → ``PlainBackend``) against floci-gcp / floci-az.

    uv run python probes/multicloud/lifecycle.py gcp|azure [--only <tf type>]

Per type, in dependency order: provider plan of the create, create with the
ownership markers, read by id, update (provider plan + apply), drift made
out of band through the emulator's REST API, read again, revert (update
with the prior observed), owner search / natural key / recover, import,
the provider plan of a create-only change (requires_replace), then deletes in
reverse order and a read of each (absent). Writes results/lifecycle-<cloud>.json
(timings in ms, outcome or error per step). Engine code is used read-only.

Prerequisites: the emulators (README.md here), ``install.py`` and ``build.py``.
"""
from __future__ import annotations

import json
import os
import ssl
import sys
import time
import traceback
import urllib.request
from pathlib import Path
from typing import Any

from buldoz_engine.backend import BackendClient
from buldoz_engine.markers import marker_tags
from buldoz_provider.install import install

HERE = Path(__file__).resolve().parent
STORE, STACK = "q7k2m4p9x3rtbv5n", "probe"
GCP_EP = "http://127.0.0.1:19588"
AZ_EP = "https://localhost:19577"
SUB = "00000000-0000-0000-0000-000000000001"
TENANT = "00000000-0000-0000-0000-000000000002"
RG = "bdz-probe-rg"


def rest(method: str, url: str, body: Any = None, ca: str | None = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer fake"})
    ctx = ssl.create_default_context(cafile=ca) if ca else None
    with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


# --------------------------------------------------------------------------- the clouds


def gcp() -> dict[str, Any]:
    p = "bdz-probe"
    cfg = {"project": p, "region": "europe-west1"}
    comp = f"{GCP_EP}/compute/v1/projects/{p}"
    long_addr = "network/subnets/" + "a" * 40  # a nested address: always digest-encoded on GCP
    cases = [
        {"type": "google_compute_network", "address": "net",
         "create": {"name": "bdz-net", "auto_create_subnetworks": False, "description": "v1"},
         "update": {"name": "bdz-net", "auto_create_subnetworks": False, "description": "v1",
                    "routing_mode": "GLOBAL"},
         "replace": {"name": "bdz-net", "auto_create_subnetworks": False, "description": "v2"},
         "drift": lambda: rest("PATCH", f"{comp}/global/networks/bdz-net", {"description": "changed outside"})},
        {"type": "google_compute_subnetwork", "address": long_addr,
         "create": {"name": "bdz-sub", "network": "projects/bdz-probe/global/networks/bdz-net",
                    "ip_cidr_range": "10.10.0.0/24", "region": "europe-west1"},
         "update": {"name": "bdz-sub", "network": "projects/bdz-probe/global/networks/bdz-net",
                    "ip_cidr_range": "10.10.0.0/24", "region": "europe-west1", "private_ip_google_access": True},
         "replace": {"name": "bdz-sub", "network": "projects/bdz-probe/global/networks/bdz-net",
                     "ip_cidr_range": "10.10.0.0/24", "region": "europe-west1", "description": "x"},
         "drift": lambda: rest("POST", f"{comp}/regions/europe-west1/subnetworks/bdz-sub/setPrivateIpGoogleAccess",
                               {"privateIpGoogleAccess": False})},
        {"type": "google_compute_firewall", "address": "fw",
         "create": {"name": "bdz-fw", "network": "projects/bdz-probe/global/networks/bdz-net",
                    "source_ranges": ["10.0.0.0/8"], "allow": [{"protocol": "tcp", "ports": ["22"]}]},
         "update": {"name": "bdz-fw", "network": "projects/bdz-probe/global/networks/bdz-net",
                    "source_ranges": ["10.0.0.0/8", "192.168.0.0/16"],
                    "allow": [{"protocol": "tcp", "ports": ["22", "443"]}]},
         "replace": {"name": "bdz-fw", "network": "projects/bdz-probe/global/networks/other",
                     "source_ranges": ["10.0.0.0/8"], "allow": [{"protocol": "tcp", "ports": ["22"]}]},
         "drift": lambda: rest("PATCH", f"{comp}/global/firewalls/bdz-fw", {"sourceRanges": ["0.0.0.0/0"]})},
        {"type": "google_storage_bucket", "address": "Bucket/Logs",
         "create": {"name": "bdz-probe-bucket", "location": "EU", "force_destroy": True,
                    "labels": {"team": "infra"}},
         "update": {"name": "bdz-probe-bucket", "location": "EU", "force_destroy": True,
                    "labels": {"team": "platform"}},
         "replace": {"name": "bdz-probe-bucket", "location": "US", "force_destroy": True,
                     "labels": {"team": "platform"}},
         "drift": lambda: rest("PATCH", f"{GCP_EP}/storage/v1/b/bdz-probe-bucket",
                               {"labels": {"team": "platform", "foreign": "x",
                                           **{k: None for k in ()}}})},
    ]
    return {"kind": "tfgoogle", "source": "registry.opentofu.org/hashicorp/google", "version": "8.12.0",
            "config": cfg, "credentials": {"access_token": "fake"}, "env": {}, "cases": cases}


def azure() -> dict[str, Any]:
    ca = str(HERE / "out" / "ca-bundle.pem")
    arm = f"{AZ_EP}/subscriptions/{SUB}/resourceGroups/{RG}/providers/Microsoft.Network"
    rg_id = f"/subscriptions/{SUB}/resourceGroups/{RG}"
    cases = [
        {"type": "azurerm_resource_group", "address": "rg",
         "create": {"name": RG, "location": "westeurope", "tags": {"team": "infra"}},
         "update": {"name": RG, "location": "westeurope", "tags": {"team": "platform"}},
         "replace": {"name": RG, "location": "northeurope", "tags": {"team": "platform"}},
         "drift": lambda: rest("PATCH", f"{AZ_EP}{rg_id}?api-version=2021-04-01",
                               {"tags": {"team": "platform", "foreign": "x"}}, ca)},
        {"type": "azurerm_virtual_network", "address": "network/vnet",
         "create": {"name": "bdz-vnet", "resource_group_name": RG, "location": "westeurope",
                    "address_space": ["10.20.0.0/16"]},
         "update": {"name": "bdz-vnet", "resource_group_name": RG, "location": "westeurope",
                    "address_space": ["10.20.0.0/16"], "tags": {"tier": "net"}},
         "replace": {"name": "bdz-vnet", "resource_group_name": RG, "location": "northeurope",
                     "address_space": ["10.20.0.0/16"], "tags": {"tier": "net"}},
         "drift": lambda: rest("PATCH", f"{arm}/virtualNetworks/bdz-vnet?api-version=2024-05-01",
                               {"tags": {"tier": "net", "foreign": "x"}}, ca)},
        {"type": "azurerm_subnet", "address": "network/subnet",
         "create": {"name": "bdz-sub", "resource_group_name": RG, "virtual_network_name": "bdz-vnet",
                    "address_prefixes": ["10.20.1.0/24"]},
         "update": {"name": "bdz-sub", "resource_group_name": RG, "virtual_network_name": "bdz-vnet",
                    "address_prefixes": ["10.20.1.0/24"], "service_endpoints": None,
                    "private_endpoint_network_policies": "Enabled"},
         "replace": {"name": "bdz-sub", "resource_group_name": RG, "virtual_network_name": "other",
                     "address_prefixes": ["10.20.1.0/24"]},
         "drift": None},
        {"type": "azurerm_network_security_group", "address": "network/nsg",
         "create": {"name": "bdz-nsg", "resource_group_name": RG, "location": "westeurope",
                    "security_rule": [{"name": "ssh", "priority": 100, "direction": "Inbound", "access": "Allow",
                                       "protocol": "Tcp", "source_port_range": "*", "destination_port_range": "22",
                                       "source_address_prefix": "10.0.0.0/8", "destination_address_prefix": "*"}]},
         "update": {"name": "bdz-nsg", "resource_group_name": RG, "location": "westeurope", "tags": {"t": "1"},
                    "security_rule": [{"name": "ssh", "priority": 100, "direction": "Inbound", "access": "Allow",
                                       "protocol": "Tcp", "source_port_range": "*", "destination_port_range": "22",
                                       "source_address_prefix": "192.168.0.0/16",
                                       "destination_address_prefix": "*"}]},
         "replace": {"name": "bdz-nsg", "resource_group_name": RG, "location": "northeurope", "tags": {"t": "1"}},
         "drift": lambda: rest("PATCH", f"{arm}/networkSecurityGroups/bdz-nsg?api-version=2024-05-01",
                               {"tags": {"t": "1", "foreign": "x"}}, ca)},
    ]
    return {"kind": "tfazurerm", "source": "registry.opentofu.org/hashicorp/azurerm", "version": "5.16.0",
            "config": {"subscription_id": SUB, "tenant_id": TENANT},
            "credentials": {"client_id": "11111111-1111-1111-1111-111111111111",
                            "client_secret": "floci-az-dev-secret"},
            "env": {"SSL_CERT_FILE": ca}, "cases": cases}


def sh(*cmd: str) -> str:
    import subprocess

    return subprocess.run(list(cmd), capture_output=True, text=True, check=True).stdout


def kubectl(*args: str) -> str:
    return sh("podman", "exec", "bdz-mc-k3s", "kubectl", *args)


def psql(sql: str, db: str = "postgres") -> str:
    return sh("podman", "exec", "bdz-mc-pg", "psql", "-U", "postgres", "-d", db, "-c", sql)


def k8s() -> dict[str, Any]:
    meta = lambda name, **kw: [{"name": name, **kw}]  # noqa: E731 - the metadata block (list of one)
    dep_spec = lambda replicas: [{  # noqa: E731
        "replicas": str(replicas),
        "selector": [{"match_labels": {"app": "web"}}],
        "template": [{"metadata": [{"labels": {"app": "web"}}],
                      "spec": [{"container": [{"name": "web", "image": "nginx:1.27"}]}]}]}]
    cases = [
        {"type": "kubernetes_namespace_v1", "address": "ns",
         "create": {"metadata": meta("bdz-probe", labels={"team": "infra"})},
         "update": {"metadata": meta("bdz-probe", labels={"team": "platform"})},
         "replace": {"metadata": meta("bdz-probe-2", labels={"team": "platform"})},
         "drift": lambda: kubectl("label", "namespace", "bdz-probe", "team=hacked", "foreign=x", "--overwrite")},
        {"type": "kubernetes_config_map_v1", "address": "app/config",
         "create": {"metadata": meta("cfg", namespace="bdz-probe"), "data": {"mode": "a"}},
         "update": {"metadata": meta("cfg", namespace="bdz-probe"), "data": {"mode": "b"}},
         "replace": {"metadata": meta("cfg", namespace="other"), "data": {"mode": "b"}},
         # another field manager (server-side apply) adds a key and changes ours
         "drift": lambda: kubectl("patch", "configmap", "cfg", "-n", "bdz-probe", "--type=merge",
                                  "-p", '{"data":{"mode":"hacked","added":"by-kubectl"}}')},
        {"type": "kubernetes_deployment_v1", "address": "app/web",
         "create": {"metadata": meta("web", namespace="bdz-probe"), "spec": dep_spec(1), "wait_for_rollout": False},
         "update": {"metadata": meta("web", namespace="bdz-probe"), "spec": dep_spec(2), "wait_for_rollout": False},
         "replace": {"metadata": meta("web", namespace="other"), "spec": dep_spec(2), "wait_for_rollout": False},
         # an HPA-like controller scales it: the classic "field owned by someone else"
         "drift": lambda: kubectl("scale", "deployment", "web", "-n", "bdz-probe", "--replicas=5")},
    ]
    return {"kind": "tfk8s", "source": "registry.opentofu.org/hashicorp/kubernetes", "version": "3.6.0",
            "config": {"cluster": "k3s-probe", "kubeconfig": "/tmp/mc-probe/kubeconfig"}, "credentials": {},
            "env": {}, "cases": cases}


def pg() -> dict[str, Any]:
    cases = [
        {"type": "postgresql_role", "address": "role", "name_key": "name",
         "create": {"name": "bdz_app", "login": True, "connection_limit": 10},
         "update": {"name": "bdz_app", "login": True, "connection_limit": 20},
         "replace": {"name": "bdz_app2", "login": True, "connection_limit": 20},
         "drift": lambda: psql("ALTER ROLE bdz_app CONNECTION LIMIT 5")},
        {"type": "postgresql_database", "address": "db",
         "create": {"name": "bdz_db", "owner": "bdz_app"},
         "update": {"name": "bdz_db", "owner": "bdz_app", "connection_limit": 50},
         "replace": {"name": "bdz_db", "owner": "bdz_app", "connection_limit": 50, "template": "template1"},
         "drift": None},
        {"type": "postgresql_schema", "address": "db/schema",
         "create": {"name": "app", "database": "bdz_db", "owner": "bdz_app"},
         "update": {"name": "app", "database": "bdz_db", "owner": "postgres"},
         "replace": {"name": "app", "database": "postgres", "owner": "postgres"},
         "drift": None},
        {"type": "postgresql_grant", "address": "db/grant",
         "create": {"database": "bdz_db", "role": "bdz_app", "schema": "app", "object_type": "schema",
                    "privileges": ["USAGE"]},
         "update": {"database": "bdz_db", "role": "bdz_app", "schema": "app", "object_type": "schema",
                    "privileges": ["USAGE", "CREATE"]},
         "replace": {"database": "bdz_db", "role": "bdz_app", "schema": "app", "object_type": "table",
                     "privileges": ["SELECT"]},
         # another grant on the same (role, schema): the grant resource's set is exclusive
         "drift": lambda: psql("REVOKE CREATE ON SCHEMA app FROM bdz_app", "bdz_db")},
        {"type": "postgresql_default_privileges", "address": "db/defaults",
         "create": {"database": "bdz_db", "role": "bdz_app", "schema": "app", "owner": "postgres",
                    "object_type": "table", "privileges": ["SELECT"]},
         "update": {"database": "bdz_db", "role": "bdz_app", "schema": "app", "owner": "postgres",
                    "object_type": "table", "privileges": ["SELECT", "INSERT"]},
         "replace": {"database": "bdz_db", "role": "bdz_app", "schema": "app", "owner": "bdz_app",
                     "object_type": "table", "privileges": ["SELECT", "INSERT"]},
         "drift": None},
    ]
    return {"kind": "tfpg", "source": "registry.opentofu.org/cyrilgdn/postgresql", "version": "1.27.0",
            "signing_keys": ["3F2775D8EBF631141A8353BD418F268A88A6D481"],
            "config": {"host": "127.0.0.1", "port": 15432},
            "credentials": {"username": "postgres", "password": "probe-not-secret"}, "env": {}, "cases": cases}


def github() -> dict[str, Any]:
    # read-only: the token has no delete_repo scope, so no repository is created (a probe could not remove it)
    cases = [
        {"type": "github_repository", "address": "repo", "readonly": True, "identifier": {"id": "buldoz"},
         "natural": {"name": "buldoz"}},
        {"type": "github_issue_label", "address": "label", "readonly": True, "identifier": {"id": "buldoz:bug"},
         "natural": {"repository": "buldoz", "name": "bug"}},
    ]
    return {"kind": "tfgithub", "source": "registry.opentofu.org/integrations/github", "version": "6.13.0",
            "signing_keys": ["F31928FACE52F1A13A6C60EA38027F80D7FD5FB2"],
            "config": {"owner": "buldoz-dev"}, "credentials": {"token": os.environ.get("GITHUB_TOKEN", "")},
            "env": {}, "cases": cases}


CLOUDS = {"gcp": gcp, "azure": azure, "k8s": k8s, "pg": pg, "github": github}


# --------------------------------------------------------------------------- the run


class Log:
    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []

    def step(self, case: str, name: str, fn, *args, **kwargs) -> Any:
        t0 = time.perf_counter()
        rec: dict[str, Any] = {"type": case, "step": name}
        try:
            out = fn(*args, **kwargs)
            rec["ok"] = True
            return out
        except Exception as exc:  # noqa: BLE001 - a probe records every failure
            rec["ok"] = False
            rec["error"] = f"{type(exc).__name__}: {exc}"[:1500]
            if os.environ.get("PROBE_TRACE"):
                traceback.print_exc()
            return None
        finally:
            rec["ms"] = round((time.perf_counter() - t0) * 1000, 1)
            self.steps.append(rec)
            status = "ok " if rec["ok"] else "ERR"
            print(f"{status} {rec['ms']:>9.1f} ms  {case:34} {name:24} {rec.get('error', '')[:300]}", flush=True)

    def note(self, case: str, name: str, value: Any) -> None:
        self.steps[-1].setdefault("notes", {})[name] = value
        print(f"    {case:34} {name}: {json.dumps(value, default=str)[:400]}", flush=True)


def strip(props: dict[str, Any] | None, keep: tuple[str, ...]) -> dict[str, Any]:
    return {k: v for k, v in (props or {}).items() if k in keep}


def run(which: str, only: str | None) -> None:
    cloud = CLOUDS[which]()
    kind, cfg = cloud["kind"], cloud["config"]
    overlay = json.loads((HERE / "overlays" / os.environ.get("PROBE_OVERLAY", f"{kind}.json")).read_text())
    codec = overlay["ownership_codec"]
    path, pin = install(cloud["source"], cloud["version"], signing_keys=cloud.get("signing_keys", ()))
    zip_hash = pin["hashes"]["linux_amd64"]
    log = Log()
    t0 = time.perf_counter()
    client = BackendClient(kind, [str(path)], env={**os.environ, **cloud["env"]}, binary=str(path),
                           plain_overlay=overlay, schema_key=zip_hash, pin=zip_hash).start()
    log.steps.append({"type": "-", "step": "start", "ok": True, "ms": round((time.perf_counter() - t0) * 1000, 1)})
    backend = f"{kind}.probe"
    for phase in ("observe", "apply"):
        client.update_credentials(backend, cfg, phase, cloud["credentials"])
    created: list[tuple[str, Any, dict]] = []
    try:
        who = log.step("-", "whoami", client.whoami, backend, cfg, "observe")
        if who:
            log.note("-", "identity", {k: v for k, v in who.items() if k != "ownership_codec"})
        for case in cloud["cases"]:
            tf_type = case["type"]
            if only and tf_type != only:
                continue
            t = f"{kind}:{tf_type}"
            spec = overlay["types"][t]
            if case.get("readonly"):
                ident = case["identifier"]
                [slot] = log.step(tf_type, "read by_ids", client.observe, backend, cfg,
                                  [{"type": t, "by_ids": [ident]}]) or [{}]
                obs = (slot.get("observations") or [{}])[0].get("properties") if slot else None
                log.note(tf_type, "found", bool(obs))
                if obs:
                    log.note(tf_type, "some properties", {k: obs[k] for k in list(obs)[:8]})
                imp = log.step(tf_type, "import", client.import_, backend, cfg, type_name=t, identifier=ident)
                if imp:
                    log.note(tf_type, "import pid", imp.get("pid"))
                [slot] = log.step(tf_type, "by_natural_key", client.observe, backend, cfg,
                                  [{"type": t, "by_natural_key": [case["natural"]]}]) or [{}]
                if slot:
                    log.note(tf_type, "natural key pids", [o["pid"] for o in slot.get("observations") or []])
                continue
            markers = marker_tags(codec, STORE, STACK, case["address"])
            plan = log.step(tf_type, "plan create", client.plan_resource, backend, cfg, type_name=t,
                            desired=case["create"], ownership_tags=markers)
            if plan:
                log.note(tf_type, "planned unknowns",
                         sorted(k for k, v in (plan.get("planned") or {}).items()
                                if isinstance(v, dict) and v.get("$t") == "unknown") or "(see planned)")
            done = log.step(tf_type, "create", client.apply, backend, cfg, op="create", type_name=t,
                            desired=case["create"], ownership_tags=markers)
            if done is None:
                continue
            created.append((t, done.identifier, case))
            log.note(tf_type, "identifier", done.identifier)
            log.note(tf_type, "pid", done.pid)
            if spec.get("tag_attribute"):
                log.note(tf_type, "markers in state", (done.properties or {}).get(spec["tag_attribute"]))
            [slot] = log.step(tf_type, "read by_ids", client.observe, backend, cfg,
                              [{"type": t, "by_ids": [done.identifier]}]) or [{}]
            obs = (slot.get("observations") or [{}])[0].get("properties") if slot else None
            log.note(tf_type, "found", bool(obs) and not slot.get("absent"))
            if not obs:
                continue
            applied = dict(case["create"])
            # update: provider plan, then apply
            up = log.step(tf_type, "plan update", client.plan_resource, backend, cfg, type_name=t,
                          desired=case["update"], identifier=done.identifier,
                          prior={"observed": obs, "applied": applied}, ownership_tags=markers)
            if up:
                log.note(tf_type, "requires_replace", up.get("requires_replace"))
            upd = log.step(tf_type, "update", client.apply, backend, cfg, op="update", type_name=t,
                           desired=case["update"], identifier=done.identifier, ownership_tags=markers,
                           prior={"observed": obs, "applied": applied})
            if upd is not None:
                applied = dict(case["update"])
                obs = upd.properties or obs
            # drift out of band, then read, then revert
            if case.get("drift"):
                if log.step(tf_type, "drift (emulator REST)", case["drift"]) is not None or True:
                    [slot] = log.step(tf_type, "read after drift", client.observe, backend, cfg,
                                      [{"type": t, "by_ids": [done.identifier]}]) or [{}]
                    after = (slot.get("observations") or [{}])[0].get("properties") if slot else None
                    if after:
                        diff = {k: [obs.get(k), after.get(k)] for k in set(obs) | set(after)
                                if obs.get(k) != after.get(k)}
                        log.note(tf_type, "observed changes", diff)
                        rev = log.step(tf_type, "plan revert", client.plan_resource, backend, cfg, type_name=t,
                                       desired=case["update"], identifier=done.identifier,
                                       prior={"observed": after, "applied": applied}, ownership_tags=markers)
                        if rev:
                            log.note(tf_type, "revert requires_replace", rev.get("requires_replace"))
                        back = log.step(tf_type, "revert", client.apply, backend, cfg, op="update", type_name=t,
                                        desired=case["update"], identifier=done.identifier,
                                        ownership_tags=markers, prior={"observed": after, "applied": applied})
                        if back is not None:
                            left = {k: [after.get(k), (back.properties or {}).get(k)] for k in diff}
                            log.note(tf_type, "after revert (drifted keys: drifted → now)", left)
                            obs = back.properties or obs
            # owner search, natural key, recover, import
            if client.supports(t, "by_owner"):
                owner = {"by_owner": {"store": markers[codec["keys"]["managed_by"]],
                                      "stack": markers[codec["keys"]["stack"]]}}
                [slot] = log.step(tf_type, "by_owner", client.observe, backend, cfg, [{"type": t, **owner}]) or [{}]
                if slot:
                    log.note(tf_type, "owner pids", [o["pid"] for o in slot.get("observations") or []])
            else:
                log.steps.append({"type": tf_type, "step": "by_owner", "ok": False, "ms": 0,
                                  "error": "not supported (no list resource or no tag attribute)"})
                print(f"--- {'':>9}     {tf_type:34} by_owner                 not supported")
            if spec.get("tag_attribute") is None:
                from build import PG_KEYS

                keys = PG_KEYS.get(tf_type) or ["name"]
                nk = {k: case["create"][k] for k in keys if k in case["create"]} or \
                    {"name": case["create"].get("name")}
                if nk:
                    [slot] = log.step(tf_type, "by_natural_key", client.observe, backend, cfg,
                                      [{"type": t, "by_natural_key": [nk]}]) or [{}]
                    if slot:
                        log.note(tf_type, "natural key pids", [o["pid"] for o in slot.get("observations") or []])
            rec = log.step(tf_type, "identify recover", client.identify, backend, cfg, type_name=t, mode="recover",
                           desired=case["create"], ownership_tags=markers)
            if rec:
                log.note(tf_type, "recover", rec)
            imp = log.step(tf_type, "import", client.import_, backend, cfg, type_name=t, identifier=done.identifier)
            if imp:
                log.note(tf_type, "import pid == create pid", imp.get("pid") == done.pid)
                if spec.get("tag_attribute"):
                    log.note(tf_type, "imported tags", (imp.get("properties") or {}).get(spec["tag_attribute"]))
            rp = log.step(tf_type, "plan create-only change", client.plan_resource, backend, cfg, type_name=t,
                          desired=case["replace"], identifier=done.identifier,
                          prior={"observed": obs, "applied": applied}, ownership_tags=markers)
            if rp:
                log.note(tf_type, "requires_replace", rp.get("requires_replace"))
    finally:
        for t, ident, case in reversed(created):
            [slot] = client.observe(backend, cfg, [{"type": t, "by_ids": [ident]}]) or [{}]
            obs = (slot.get("observations") or [{}])[0].get("properties") if slot else {}
            log.step(t.split(":", 1)[1], "delete", client.apply, backend, cfg, op="delete", type_name=t,
                     identifier=ident, prior={"observed": obs or {}})
            [slot] = log.step(t.split(":", 1)[1], "read after delete", client.observe, backend, cfg,
                              [{"type": t, "by_ids": [ident]}]) or [{}]
            if slot:
                log.note(t.split(":", 1)[1], "absent", bool(slot.get("absent")))
        log.note("-", "rpc counts", {r: client.rpc_log.count(r) for r in sorted(set(client.rpc_log))})
        client.close()
    out = HERE / "results" / f"lifecycle-{which}{'-' + only if only else ''}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(log.steps, indent=1, default=str) + "\n", "utf-8")


if __name__ == "__main__":
    only = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else None
    run(sys.argv[1], only)
