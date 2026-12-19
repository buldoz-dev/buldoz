"""Build the probe's registry bundles and plain-provider overlays for
hashicorp/google (kind ``tfgoogle``) and hashicorp/azurerm (``tfazurerm``)
with the step-4 tools: ``tfplugin_layer`` (generated) + a curated layer
(below) → ``build`` → ``plain_overlay``. Throwaway: written for the probe,
not wired into CI.

    uv run python probes/multicloud/build.py [--full]

``--full`` also imports every type of both providers (timing, skipped types,
notes) into results/import-<kind>.json.
"""
from __future__ import annotations

import copy
import json
import sys
import time
from pathlib import Path

from buldoz_registry import base_of, build, layer_from_docs, plain_overlay, tfplugin_layer
from buldoz_registry.tfplugin import load_recording, write_recording

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"  # bundles (git-ignored: generated from MPL schemas)
GCP_EP = "http://127.0.0.1:19588"
AZ_HOST = "localhost:19577"

GCP_TYPES = ["google_compute_network", "google_compute_subnetwork", "google_compute_firewall",
             "google_storage_bucket"]
AZ_TYPES = ["azurerm_resource_group", "azurerm_virtual_network", "azurerm_subnet",
            "azurerm_network_security_group", "azurerm_storage_account"]

GCP_CODEC = {"keys": {"managed_by": "buldoz-managed-by", "stack": "buldoz-stack", "address": "buldoz-address"},
             "value_charset": "[a-z0-9_-]", "value_max": 63, "case_sensitive": True}
AZ_CODEC = {"keys": {"managed_by": "buldoz:managed-by", "stack": "buldoz:stack", "address": "buldoz:address"},
            "value_charset": "[\\p{L}\\p{Z}\\p{N}_.:/=+\\-@]", "value_max": 256, "case_sensitive": True}

BASES = {
    "tfgoogle": {
        "kind": "tfgoogle", "provider": "registry.opentofu.org/hashicorp/google", "launch": {"auto_mtls": False},
        "identity_config": ["project", "region"], "global_config": ["region"],
        "provider_config": {
            "project": "config.project", "region": "config.region",
            "access_token": "credentials.access_token",
            "compute_custom_endpoint": f"{GCP_EP}/compute/v1/",
            "storage_custom_endpoint": f"{GCP_EP}/storage/v1/",
            "resource_manager_custom_endpoint": f"{GCP_EP}/v1/",
            "user_project_override": False,
            "add_terraform_attribution_label": False,  # else every object gets goog-terraform-provisioned
        },
        "identity": {"data_source": "google_client_config", "principal": "project", "fields": {"project": "project"}},
        "list_config": {"project": "config.project", "region": "config.region"},
        "ownership_codec": GCP_CODEC, "max_inflight": 8,
    },
    "tfazurerm": {
        "kind": "tfazurerm", "provider": "registry.opentofu.org/hashicorp/azurerm", "launch": {"auto_mtls": False},
        "identity_config": ["subscription_id"],
        "provider_config": {
            "features": [{}], "use_cli": False, "environment": "stack", "metadata_host": AZ_HOST,
            "resource_provider_registrations": "none",
            "subscription_id": "config.subscription_id", "tenant_id": "config.tenant_id",
            "client_id": "credentials.client_id", "client_secret": "credentials.client_secret",
        },
        "identity": {"data_source": "azurerm_client_config", "principal": "object_id",
                     "fields": {"subscription_id": "subscription_id", "tenant_id": "tenant_id"}},
        "list_config": {"subscription_id": "config.subscription_id"},
        "ownership_codec": AZ_CODEC, "max_inflight": 8,
    },
}


def trimmed(rec: Path, types: list[str], data_sources: list[str]) -> Path:
    """The recording with only the probe's resource types (and the whoami data source)."""
    doc = load_recording(rec)
    ps = doc["GetSchema"] if "GetSchema" in doc else doc["GetProviderSchema"]
    ps["resource_schemas"] = {k: v for k, v in ps["resource_schemas"].items() if k in types}
    ps["data_source_schemas"] = {k: v for k, v in (ps.get("data_source_schemas") or {}).items() if k in data_sources}
    for key in ("list_resource_schemas", "ephemeral_resource_schemas", "functions", "action_schemas"):
        if key in ps:
            ps[key] = {k: v for k, v in ps[key].items() if k in types} if key == "list_resource_schemas" else {}
    meta = doc.get("GetMetadata") or {}
    for key, value in list(meta.items()):
        if isinstance(value, list):
            meta[key] = [v for v in value if not isinstance(v, dict) or v.get("type_name") in types + data_sources]
    ids = (doc.get("GetResourceIdentitySchemas") or {}).get("identity_schemas")
    if ids:
        doc["GetResourceIdentitySchemas"]["identity_schemas"] = {k: v for k, v in ids.items() if k in types}
    out = OUT / rec.name.replace(".json", "-probe.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    write_recording(out, doc)
    return out


def curated_docs(generated, kind: str, specs: dict[str, dict]) -> list:
    """Curated overlays: each changed point names the generated value it replaces."""
    docs = []
    for tf_type, spec in specs.items():
        name = f"{kind}:{tf_type}"
        doc = {"type": name, **copy.deepcopy(spec["set"])}
        doc["overrides"] = {p: {"base": base_of([generated], name, p), "reason": spec["why"]}
                            for p in spec["set"] if base_of([generated], name, p)}
        docs.append((doc, f"{tf_type}.yaml"))
    return docs


GCP_LABELS = {"strategy": "tags", "tag_property": ["labels"], "tag_format": "map", "tag_on_create": True,
              "tag_api": "inline", "idempotency": "none"}
GCP_CURATED = {
    # natural identity `name` (+ the engine fills `id`: overlay read_id). Measured on floci-gcp: with the
    # generated identity `id` alone, hashicorp/google's reads build their URL from `name` (null) and read
    # the collection: an empty object answered as found; deletes are silent no-ops (objects left behind).
    "google_compute_network": {"set": {"identity": {"primary": [["name"]], "location": "global",
                                                    "assigned": "derived", "natural_key": [["name"]]},
                                       "ownership": {"strategy": "natural_key", "idempotency": "natural_key"}},
                               "why": "no labels on Compute networks: natural key name; global in a project"},
    "google_compute_firewall": {"set": {"identity": {"primary": [["name"]], "location": "global",
                                                     "assigned": "derived", "natural_key": [["name"]]},
                                        "ownership": {"strategy": "natural_key", "idempotency": "natural_key"}},
                                "why": "no labels on Compute firewalls: natural key name; global in a project"},
    "google_compute_subnetwork": {"set": {"identity": {"primary": [["name"]], "location": "regional",
                                                       "assigned": "derived", "natural_key": [["name"]]},
                                          "ownership": {"strategy": "natural_key", "idempotency": "natural_key"}},
                                  "why": "no labels on subnetworks: natural key name, regional"},
    "google_storage_bucket": {"set": {"identity": {"primary": [["name"]], "location": "global",
                                                   "assigned": "derived", "natural_key": [["name"]]},
                                      "ownership": GCP_LABELS,
                                      "observe": {"bulk": True, "selectors": ["by_ids", "by_owner"],
                                                  "tag_filter": "client"}},
                              "why": "bucket labels carry the markers (labels, not tags); bucket names are global; "
                                     "id == name (overlay read_id)"},
}
# curated per-type overlay keys (base `types`). The project is a literal: read_id_format formats identity
# values only, it cannot name a backend config key (engine gap G-2 of docs/plan/multicloud-probe.md).
GCP_TYPES_BASE = {
    "tfgoogle:google_storage_bucket": {"read_id": "id"},
    "tfgoogle:google_compute_network": {"read_id": "id", "read_id_format": "projects/bdz-probe/global/networks/{name}"},
    "tfgoogle:google_compute_firewall": {"read_id": "id",
                                         "read_id_format": "projects/bdz-probe/global/firewalls/{name}"},
    "tfgoogle:google_compute_subnetwork": {
        "read_id": "id", "read_id_format": "projects/bdz-probe/regions/europe-west1/subnetworks/{name}"},
}
AZ_CURATED = {
    "azurerm_subnet": {"set": {"ownership": {"strategy": "state_only", "idempotency": "none"}},
                       "why": "Azure subnets carry no tags"},
}


# --------------------------------------------------------------------------- shapes without cloud tags

K8S_TYPES = ["kubernetes_namespace_v1", "kubernetes_config_map_v1", "kubernetes_deployment_v1", "kubernetes_manifest"]
PG_TYPES = ["postgresql_role", "postgresql_database", "postgresql_schema", "postgresql_grant",
            "postgresql_default_privileges"]
GH_TYPES = ["github_repository", "github_issue_label", "github_branch_protection", "github_actions_secret"]

# Kubernetes label values: <= 63, [A-Za-z0-9._-], alphanumeric at both ends (the codec cannot say "ends")
K8S_CODEC = {"keys": {"managed_by": "buldoz.dev/managed-by", "stack": "buldoz.dev/stack",
                      "address": "buldoz.dev/address"},
             "value_charset": "[A-Za-z0-9._-]", "value_max": 63, "case_sensitive": True}
NO_TAGS_CODEC = AZ_CODEC  # never used: no type of these providers carries tags

BASES.update({
    "tfk8s": {
        "kind": "tfk8s", "provider": "registry.opentofu.org/hashicorp/kubernetes", "launch": {"auto_mtls": False},
        "identity_config": ["cluster"],
        "provider_config": {"config_path": "config.kubeconfig"},
        # no caller-identity data source in hashicorp/kubernetes: the server version is all whoami gets
        "identity": {"data_source": "kubernetes_server_version", "principal": "version", "fields": {}},
        "ownership_codec": K8S_CODEC, "max_inflight": 8,
    },
    "tfpg": {
        "kind": "tfpg", "provider": "registry.opentofu.org/cyrilgdn/postgresql", "launch": {"auto_mtls": False},
        "identity_config": ["host", "port"],
        "provider_config": {"host": "config.host", "port": "config.port", "sslmode": "disable",
                            "username": "credentials.username", "password": "credentials.password",
                            "superuser": False, "connect_timeout": 5},
        "ownership_codec": NO_TAGS_CODEC, "max_inflight": 4,
    },
    "tfgithub": {
        "kind": "tfgithub", "provider": "registry.opentofu.org/integrations/github", "launch": {"auto_mtls": False},
        "identity_config": ["owner"],
        "provider_config": {"owner": "config.owner", "token": "credentials.token"},
        # github_user needs `username` (\"\" = the caller): the overlay cannot pass data-source arguments
        "identity": {"data_source": "github_user", "principal": "login", "fields": {}},
        "ownership_codec": NO_TAGS_CODEC, "max_inflight": 4,
    },
})

K8S_CURATED = {}
PG_KEYS = {"postgresql_role": ["name"], "postgresql_database": ["name"], "postgresql_schema": ["database", "name"],
           "postgresql_grant": ["role", "database", "schema", "object_type"],
           "postgresql_default_privileges": ["role", "database", "schema", "owner", "object_type"]}
PG_CURATED = {t: {"set": {"identity": {"primary": [[k] for k in keys], "location": "regional", "assigned": "derived",
                                       "natural_key": [[k] for k in keys]},
                          "ownership": {"strategy": "natural_key", "idempotency": "natural_key"}},
                  "why": "PostgreSQL objects carry no tags: their names are the key"} for t, keys in PG_KEYS.items()}
GH_CURATED = {}
# the provider's id from the natural identity (the engine fills it: overlay read_id)
PG_TYPES_BASE = {f"tfpg:{t}": {"read_id": "id", "read_id_format": "_".join("{%s}" % k for k in keys)}
                 for t, keys in PG_KEYS.items()}
PG_TYPES_BASE["tfpg:postgresql_schema"]["read_id_format"] = "{database}.{name}"


def main(full: bool) -> None:
    recs = {"tfgoogle": HERE / "recordings" / "hashicorp-google-8.12.0.json",
            "tfazurerm": HERE / "recordings" / "hashicorp-azurerm-5.16.0.json",
            "tfk8s": HERE / "recordings" / "hashicorp-kubernetes-3.6.0.json",
            "tfpg": HERE / "recordings" / "hashicorp-postgresql-1.27.0.json",
            "tfgithub": HERE / "recordings" / "hashicorp-github-6.13.0.json"}
    if full:
        for kind, rec in recs.items():
            t0 = time.perf_counter()
            layer = tfplugin_layer(rec, ns=kind)
            t1 = time.perf_counter()
            result = build([layer], ns=kind, version="probe")
            t2 = time.perf_counter()
            entries = result.entries
            report = {"import_s": round(t1 - t0, 2), "build_s": round(t2 - t1, 2), "types": len(entries),
                      "skipped": len(layer.skipped), "skipped_examples": dict(list(layer.skipped.items())[:8]),
                      "notes": len(layer.notes), "notes_examples": layer.notes[:8],
                      "ownership": {}, "identity_id": 0, "bulk": 0}
            for e in entries.values():
                s = e["ownership"]["strategy"]
                report["ownership"][s] = report["ownership"].get(s, 0) + 1
                report["identity_id"] += e["identity"]["primary"] == [["id"]]
                report["bulk"] += bool(e["observe"]["bulk"])
            (HERE / "results").mkdir(exist_ok=True)
            (HERE / "results" / f"import-{kind}.json").write_text(json.dumps(report, indent=1) + "\n", "utf-8")
            print(kind, json.dumps({k: v for k, v in report.items() if not k.endswith("examples")}))

    plan = {"tfgoogle": (GCP_TYPES, ["google_client_config"], GCP_CURATED),
            "tfazurerm": (AZ_TYPES, ["azurerm_client_config"], AZ_CURATED),
            "tfk8s": (K8S_TYPES, ["kubernetes_server_version"], K8S_CURATED),
            "tfpg": (PG_TYPES, [], PG_CURATED),
            "tfgithub": (GH_TYPES, ["github_user"], GH_CURATED)}
    for kind, (types, ds, specs) in plan.items():
        rec = trimmed(recs[kind], types, ds)
        generated = tfplugin_layer(rec, ns=kind)
        if generated.skipped:
            print(kind, "skipped by the importer:", generated.skipped)
        curated = layer_from_docs("curated", curated_docs(generated, kind, specs))
        result = build([generated, curated], ns=kind, version="probe", out_dir=OUT / kind / "bundle")
        base = {**BASES[kind], "types": {"tfgoogle": GCP_TYPES_BASE, "tfpg": PG_TYPES_BASE}.get(kind, {})}
        overlay = plain_overlay(result.entries, base)
        (HERE / "overlays").mkdir(exist_ok=True)
        (HERE / "overlays" / f"{kind}.json").write_text(json.dumps(overlay, indent=1, sort_keys=True) + "\n")
        print(kind, "bundle", result.root, "types", sorted(result.entries), "notes", result.notes)


if __name__ == "__main__":
    main("--full" in sys.argv)
