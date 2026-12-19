"""The plain-provider overlay of the fake provider (step 17).

When the fake's extension is off it is a plain Terraform provider, and the
engine needs the curated facts a tfplugin schema does not carry
(docs/plan/step17-plain.md § Overlay): the resource-type mapping, the identity
data source, the identity config, the ownership codec, the provider
configuration and the diagnostic pattern table.

``overlays/fake.json`` is generated from the fake registry by ``build`` and
checked in; a test keeps the two equal. Regenerate with
``python -m buldoz_fake.overlay <registry dir>``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .plain import IDENTITY_DATA_SOURCE, tf_type_name
from .provider import CODECS
from .registry import FakeRegistry

OVERLAY_DIR = Path(__file__).parent / "overlays"

# The fake's diagnostics read "<Class>: <Code>" (plain._cloud_diag), so one
# rule with named groups classifies them all; ExpiredToken first so it also
# asks for a credential refresh (10 § Expiry).
DIAGNOSTICS = [
    {"match": r"^Transient: (?P<code>ExpiredToken\w*|RequestExpired)$", "field": "summary", "class": "Transient",
     "refresh_credentials": True},
    {"match": r"^(?P<class>Transient|Throttled|AlreadyExists|PreconditionFailed|DependencyViolation|"
              r"OperationInProgress|NotFound|Invalid|Forbidden|QuotaExceeded|Fatal): (?P<code>\w+)$",
     "field": "summary", "class": "$class"},
]


def build(registry: FakeRegistry, profile: str = "aws") -> dict[str, Any]:
    prefix, charset, value_max, case_sensitive = CODECS[profile]
    types: dict[str, Any] = {}
    for name, spec in sorted(registry.types.items()):
        entry: dict[str, Any] = {"tf_type": tf_type_name(name), "identity": list(spec.primary)}
        if spec.global_location:
            entry["global_config"] = ["region"]
        if spec.tag_property:
            entry["tag_attribute"] = spec.tag_property
            entry["tag_format"] = spec.ownership.get("tag_format", "list_kv")
        types[name] = entry
    return {
        "kind": "fake",
        "provider": "registry.opentofu.org/buldoz/fake",
        "identity_config": ["partition", "account", "region"],
        "provider_config": {"partition": "config.partition", "account": "config.account",
                            "region": "config.region", "credentials": "credentials"},
        "identity": {"data_source": IDENTITY_DATA_SOURCE, "principal": "principal",
                     "fields": {"partition": "partition", "account": "account"}},
        "list_config": {"tags": "$owner_tags"},
        "ownership_codec": {
            "keys": {"managed_by": prefix + "managed-by", "stack": prefix + "stack", "address": prefix + "address"},
            "value_charset": charset, "value_max": value_max, "case_sensitive": case_sensitive,
        },
        "max_inflight": 8,
        "types": types,
        "diagnostics": DIAGNOSTICS,
        "permissions": {name: permissions(spec) for name, spec in sorted(registry.types.items())
                        if spec.entry.get("api_calls")},
    }


def permissions(spec: Any) -> dict[str, Any]:
    """18 level 2 (proposal, M7.1): what the fake as a plain provider calls,
    per operation key — its registry's ``api_calls`` (it makes the same calls
    either way), each object operation narrowed to the fake's resource name
    ``fake:<account>:<Type>/<identity…>`` (``{…}`` filled from the backend
    config and the values the plan knows, ``*`` when unknown); lists
    (``observe``) are never narrowed."""
    type_name = spec.name.split(":", 1)[1]
    resource = f"fake:{{config.account}}:{type_name}/" + "/".join(f"{{{p}}}" for p in spec.primary)
    return {op: {"actions": list(actions), **({} if op == "observe" else {"resource": resource})}
            for op, actions in sorted(spec.entry["api_calls"].items())}


def render(overlay: dict[str, Any]) -> str:
    return json.dumps(overlay, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m buldoz_fake.overlay <fake registry dir>", file=sys.stderr)
        return 2
    OVERLAY_DIR.mkdir(exist_ok=True)
    (OVERLAY_DIR / "fake.json").write_text(render(build(FakeRegistry(argv[0]))), "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
