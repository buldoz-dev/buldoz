"""Install a plain Terraform provider with the engine's installer (signed
SHA256SUMS, lock pin, install manifest), record its schema answers with
bdz-registry's recorder, and time each step.

    uv run python probes/multicloud/install.py google 8.12.0
    uv run python probes/multicloud/install.py cyrilgdn/postgresql 1.27.0 --tofu

``--tofu`` (probe only): a provider outside the namespaces Buldoz pins a key
for needs its signing key's fingerprint in ``signing_keys`` (13 § Providers);
here it is taken from the registry's own answer (trust on first use) and
printed, which a project must not do.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from buldoz_provider.install import install
from buldoz_registry.tfplugin import fetch, record

HERE = Path(__file__).resolve().parent


def tofu_fingerprints(source: str, version: str) -> list[str]:
    import subprocess
    import tempfile
    import urllib.request

    _, ns, name = source.split("/")
    url = f"https://registry.opentofu.org/v1/providers/{ns}/{name}/{version}/download/linux/amd64"
    req = urllib.request.Request(url, headers={"User-Agent": "buldoz-probe"})
    meta = json.load(urllib.request.urlopen(req, timeout=30))
    out = []
    with tempfile.TemporaryDirectory() as home:
        for key in meta["signing_keys"]["gpg_public_keys"]:
            subprocess.run(["gpg", "--homedir", home, "--batch", "--import"], input=key["ascii_armor"].encode(),
                           capture_output=True, check=True)
        lines = subprocess.run(["gpg", "--homedir", home, "--batch", "--with-colons", "--fingerprint"],
                               capture_output=True, text=True, check=True).stdout.splitlines()
        out = [ln.split(":")[9] for ln in lines if ln.startswith("fpr:")][:1]
    return out


def main(name: str, version: str, tofu: bool = False) -> None:
    source = f"registry.opentofu.org/{name if '/' in name else 'hashicorp/' + name}"
    name = name.split("/")[-1]
    keys = tofu_fingerprints(source, version) if tofu else []
    if keys:
        print("trust on first use (probe only):", keys)
    t0 = time.perf_counter()
    path, pin = install(source, version, signing_keys=keys)
    t1 = time.perf_counter()
    path2, _ = install(source, version, expected=pin, signing_keys=keys)  # cached: stamp check only
    t2 = time.perf_counter()
    schemas = fetch([str(path)])
    t3 = time.perf_counter()
    doc = record(schemas, provider=source, version=version, licence="MPL-2.0")
    out = HERE / "recordings" / f"hashicorp-{name}-{version}.json"
    out.parent.mkdir(exist_ok=True)
    # not committed (large, MPL): the size is what matters here
    out.write_text(json.dumps(doc), "utf-8")
    meta = doc.get("GetMetadata") or {}
    result = {
        "source": source, "version": version, "executable": str(path),
        "executable_bytes": path.stat().st_size,
        "install_s": round(t1 - t0, 2), "cached_install_ms": round((t2 - t1) * 1000, 2),
        "fetch_schemas_s": round(t3 - t2, 2),
        "provider_schema_bytes": len(schemas.provider_schema.SerializeToString()),
        "resource_types": len(schemas.provider_schema.resource_schemas),
        "data_sources": len(schemas.provider_schema.data_source_schemas),
        "list_resources": len(meta.get("list_resources") or []),
        "identity_schemas": len((doc.get("GetResourceIdentitySchemas") or {}).get("identity_schemas") or {}),
        "server_capabilities": meta.get("server_capabilities"),
        "protocol": schemas.protocol,
        "pin_platforms": len(pin["hashes"]),
        "signing_keys_tofu": keys,
    }
    print(json.dumps(result, indent=1))
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / f"install-{name}.json").write_text(json.dumps(result, indent=1) + "\n", "utf-8")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], "--tofu" in sys.argv)
