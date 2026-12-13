"""Pinned external tools for tests: OpenTofu (WP-08 drives the fake provider with it).

    path = opentofu()   # ~/.cache/buldoz/tools/opentofu/1.13.11/linux_amd64/tofu

Resolution order: ``$BULDOZ_TOFU`` (an explicit binary), then the pinned
release, downloaded once from GitHub. A download must match **both** the
SHA-256 pinned here and the release's published ``SHA256SUMS``; it is
unpacked into a fresh directory and moved into the cache only once verified.
A ``tofu`` found on ``PATH`` is not used: tests run against the pinned
version, so a result does not depend on the machine.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from .install import InstallError, current_platform

__all__ = ["OPENTOFU_SHA256", "OPENTOFU_VERSION", "opentofu", "tools_cache"]

OPENTOFU_VERSION = "1.13.11"
# SHA-256 of tofu_<version>_<os>_<arch>.zip, copied from the release's SHA256SUMS.
OPENTOFU_SHA256 = {
    "darwin_amd64": "52cb9745f7d2c0c60429afa2f775c5462345baed6888168c1df42b8ac32d873e",
    "darwin_arm64": "4566b9368d342ea4761705f2b617a05af78fac37970aa9e7b572bd5027c50449",
    "linux_amd64": "3bbd03884e96daa05e11c94ae3d785ba4506d945993c636868eb9b847e3298ba",
    "linux_arm64": "9ac9aba534832edfa9d667a818841374ec04c3355dd22d746fc3ca66a50f4c6a",
}
_RELEASES = "https://github.com/opentofu/opentofu/releases/download"
_USER_AGENT = "buldoz-tool-installer"
_TIMEOUT = 300


def tools_cache() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "buldoz" / "tools"


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:  # noqa: S310 - pinned https URL
        return response.read()


def opentofu(version: str = OPENTOFU_VERSION, *, os_arch: tuple[str, str] | None = None,
             pinned: dict[str, str] | None = None, fetch=_get) -> Path:
    """Path of a verified ``tofu`` binary (downloading the pinned release once)."""
    explicit = os.environ.get("BULDOZ_TOFU")
    if explicit:
        path = Path(explicit)
        if not (path.is_file() and os.access(path, os.X_OK)):
            raise InstallError(f"BULDOZ_TOFU={explicit} is not an executable file")
        return path
    system, arch = os_arch or current_platform()
    platform_key = f"{system}_{arch}"
    pins = pinned if pinned is not None else (OPENTOFU_SHA256 if version == OPENTOFU_VERSION else {})
    expected = pins.get(platform_key)
    if expected is None:
        raise InstallError(f"no pinned SHA-256 for OpenTofu {version} on {platform_key}")
    target = tools_cache() / "opentofu" / version / platform_key
    binary = target / "tofu"
    if binary.is_file():
        return binary

    archive = f"tofu_{version}_{platform_key}.zip"
    sums = fetch(f"{_RELEASES}/v{version}/tofu_{version}_SHA256SUMS").decode("utf-8", "replace")
    listed = {name: digest for digest, _, name in (line.partition("  ") for line in sums.splitlines()) if name}
    if archive not in listed:
        raise InstallError(f"{archive} is not listed in the release's SHA256SUMS")
    data = fetch(f"{_RELEASES}/v{version}/{archive}")
    actual = hashlib.sha256(data).hexdigest()
    if actual != listed[archive].strip().lower():
        raise InstallError(f"{archive}: sha256 {actual} does not match SHA256SUMS ({listed[archive]})")
    if actual != expected:
        raise InstallError(f"{archive}: sha256 {actual} does not match the pin ({expected})")

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".tofu-", dir=target.parent))
    try:
        archive_path = staging / archive
        archive_path.write_bytes(data)
        unpacked = staging / "unpacked"
        with zipfile.ZipFile(archive_path) as zf:
            for member in zf.namelist():  # refuse path traversal before extracting anything
                resolved = (unpacked / member).resolve()
                if not resolved.is_relative_to(unpacked.resolve()):
                    raise InstallError(f"{archive}: unsafe member {member!r}")
            zf.extractall(unpacked)
        tofu = unpacked / "tofu"
        if not tofu.is_file():
            raise InstallError(f"{archive}: no tofu binary inside")
        tofu.chmod(tofu.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        try:
            unpacked.rename(target)
        except OSError:  # another process won the race: use its copy
            if not binary.is_file():
                raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return binary
