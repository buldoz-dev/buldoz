"""Per-type facts of the probe types from the recordings (attributes, id,
identity schema, list resource and its config, label/tag attributes,
timeouts, ForceNew is not in the schema).

    uv run python probes/multicloud/schemas.py
"""
from __future__ import annotations

import json
from pathlib import Path

from buldoz_registry.tfplugin import load_recording, schemas_from_recording

HERE = Path(__file__).resolve().parent
TYPES = {
    "google-8.12.0": ["google_compute_network", "google_compute_subnetwork", "google_compute_firewall",
                      "google_storage_bucket"],
    "azurerm-5.16.0": ["azurerm_resource_group", "azurerm_virtual_network", "azurerm_subnet",
                       "azurerm_network_security_group", "azurerm_storage_account"],
    "kubernetes-3.6.0": ["kubernetes_namespace_v1", "kubernetes_config_map_v1", "kubernetes_deployment_v1",
                         "kubernetes_manifest"],
    "postgresql-1.27.0": ["postgresql_role", "postgresql_database", "postgresql_schema", "postgresql_grant",
                          "postgresql_default_privileges"],
    "github-6.13.0": ["github_repository", "github_issue_label", "github_branch_protection",
                      "github_repository_ruleset", "github_actions_secret"],
}


def flags(a) -> str:
    return "".join(c for c, on in (("R", a.required), ("O", a.optional), ("C", a.computed), ("S", a.sensitive),
                                   ("W", getattr(a, "write_only", False))) if on)


def main() -> None:
    out = {}
    for rec, names in TYPES.items():
        doc = load_recording(HERE / "recordings" / f"hashicorp-{rec}.json")
        s = schemas_from_recording(doc)
        ps = s.provider_schema
        ids = (doc.get("GetResourceIdentitySchemas") or {}).get("identity_schemas") or {}
        lists = {l["type_name"] for l in (doc["GetMetadata"].get("list_resources") or [])}
        list_schemas = getattr(ps, "list_resource_schemas", {})
        tagged = sum(1 for n, r in ps.resource_schemas.items()
                     if any(a.name in ("tags", "labels") for a in r.block.attributes))
        out[rec] = {"types": len(ps.resource_schemas), "with_tags_or_labels": tagged,
                    "provider_config": sorted(a.name for a in ps.provider.block.attributes)[:400]}
        for n in names:
            r = ps.resource_schemas[n]
            attrs = {a.name: flags(a) for a in r.block.attributes}
            blocks = [b.type_name for b in r.block.block_types]
            ident = ids.get(n)
            lcfg = None
            if n in list_schemas:
                lcfg = sorted(a.name for a in list_schemas[n].block.attributes)
            out[rec][n] = {"version": r.version, "attributes": attrs, "blocks": blocks,
                           "identity_schema": [(a["name"], "req" if a.get("required_for_import") else "opt")
                                               for a in (ident or {}).get("identity_attributes", [])],
                           "listable": n in lists, "list_config": lcfg,
                           "labels_tags": [k for k in attrs if k in ("tags", "labels", "effective_labels",
                                                                     "terraform_labels")]}
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / "schemas.json").write_text(json.dumps(out, indent=1) + "\n", "utf-8")
    for rec, d in out.items():
        print(rec, d["types"], "types,", d["with_tags_or_labels"], "with tags/labels")
        for n, f in d.items():
            if isinstance(f, dict) and "attributes" in f:
                print(" ", n, "v", f["version"], "listable", f["listable"], "list_config", f["list_config"])
                print("    identity", f["identity_schema"], "labels/tags", f["labels_tags"], "blocks", f["blocks"])
                print("    ", {k: v for k, v in f["attributes"].items()} if len(f["attributes"]) < 40 else len(f["attributes"]))


main()
