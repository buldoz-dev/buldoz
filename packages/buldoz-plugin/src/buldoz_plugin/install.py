"""Install Terraform/OpenTofu providers from a registry (13-cli-config.md § Providers).

    path, pin = install("registry.opentofu.org/hashicorp/random", "3.6.3")

Steps: registry service discovery (``/.well-known/terraform.json`` →
``providers.v1``), download metadata for the platform, download the zip,
check its SHA-256 against both the metadata ``shasum`` and the published
``SHA256SUMS`` file, unpack into ``~/.cache/buldoz/providers/<sha256>/``.
The returned pin (``{source, version, hashes: {os_arch: "sha256:…"}}``) is
what ``buldoz.lock`` records; a later install of the same version must
produce the same hash.

Not done yet: verifying the GPG signature of ``SHA256SUMS`` against the
registry's signing keys (the registry metadata carries them). Until then
trust rests on the registry's TLS plus the lock-file pin after first use.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import stat
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

__all__ = ["InstallError", "cache_root", "current_platform", "install"]

_USER_AGENT = "buldoz-provider-installer"
_TIMEOUT = 120


class InstallError(RuntimeError):
    pass


def cache_root() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "buldoz" / "providers"


def current_platform() -> tuple[str, str]:
    system = platform.system().lower()
    machine = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
        platform.machine().lower(), platform.machine().lower()
    )
    return system, machine


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:  # noqa: S310 - https registry URLs
        return response.read()


def _get_json(url: str) -> Any:
    return json.loads(_get(url))


def _split_source(source: str) -> tuple[str, str, str]:
    parts = source.split("/")
    if len(parts) != 3:
        raise InstallError(f"provider source must be <host>/<namespace>/<name>, got {source!r}")
    return parts[0], parts[1], parts[2]


def install(source: str, version: str, *, os_arch: tuple[str, str] | None = None) -> tuple[Path, dict[str, Any]]:
    """Return (path of the provider executable, lock pin)."""
    host, namespace, name = _split_source(source)
    system, arch = os_arch or current_platform()

    discovery = _get_json(f"https://{host}/.well-known/terraform.json")
    base = discovery.get("providers.v1")
    if not base:
        raise InstallError(f"{host} does not offer providers.v1")
    if base.startswith("/"):
        base = f"https://{host}{base}"
    meta = _get_json(f"{base.rstrip('/')}/{namespace}/{name}/{version}/download/{system}/{arch}")

    expected = meta["shasum"].lower()
    target = cache_root() / expected
    executable = _find_executable(target, name)
    if executable is None:
        data = _get(meta["download_url"])
        actual = hashlib.sha256(data).hexdigest()
        if actual != expected:
            raise InstallError(f"{meta['filename']}: sha256 {actual} != registry shasum {expected}")
        sums = _get(meta["shasums_url"]).decode("utf-8")
        listed = {line.split()[1]: line.split()[0].lower() for line in sums.splitlines() if line.strip()}
        if listed.get(meta["filename"]) != actual:
            raise InstallError(f"{meta['filename']} is not listed with sha256 {actual} in SHA256SUMS")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            archive = Path(tmp) / meta["filename"]
            archive.write_bytes(data)
            unpacked = Path(tmp) / "unpacked"
            with zipfile.ZipFile(archive) as zf:
                for member in zf.namelist():  # refuse path traversal in the archive
                    if member.startswith("/") or ".." in Path(member).parts:
                        raise InstallError(f"unsafe path {member!r} in {meta['filename']}")
                zf.extractall(unpacked)
            if not target.exists():
                unpacked.rename(target)
        executable = _find_executable(target, name)
        if executable is None:
            raise InstallError(f"no terraform-provider-{name} executable in {meta['filename']}")
        executable.chmod(executable.stat().st_mode | stat.S_IXUSR)

    pin = {
        "source": source,
        "version": version,
        "protocols": meta.get("protocols", []),
        "hashes": {f"{system}_{arch}": f"sha256:{expected}"},
    }
    return executable, pin


def _find_executable(directory: Path, name: str) -> Path | None:
    if not directory.is_dir():
        return None
    for candidate in sorted(directory.iterdir()):
        if candidate.is_file() and candidate.name.startswith(f"terraform-provider-{name}"):
            return candidate
    return None
