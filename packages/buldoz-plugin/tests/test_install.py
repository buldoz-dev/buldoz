"""Offline checks of the provider installer's integrity rules (network-free:
the registry is replaced by an in-memory fake)."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile

import pytest

from buldoz_plugin import install as inst


def _zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


@pytest.fixture
def registry(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    state: dict[str, bytes] = {}

    def serve(zip_bytes: bytes, *, listed_sum: str | None = None, shasum: str | None = None) -> None:
        real = hashlib.sha256(zip_bytes).hexdigest()
        meta = {
            "filename": "terraform-provider-demo_1.0.0_linux_amd64.zip",
            "download_url": "https://dl/demo.zip",
            "shasums_url": "https://dl/SHA256SUMS",
            "shasum": shasum or real,
            "protocols": ["5.0"],
        }
        state.update({
            "https://reg/.well-known/terraform.json": json.dumps({"providers.v1": "/v1/providers/"}).encode(),
            "https://reg/v1/providers/ns/demo/1.0.0/download/linux/amd64": json.dumps(meta).encode(),
            "https://dl/demo.zip": zip_bytes,
            "https://dl/SHA256SUMS": f"{listed_sum or real}  {meta['filename']}\n".encode(),
        })

    monkeypatch.setattr(inst, "_get", lambda url: state[url])
    return serve


def test_installs_and_pins_the_registry_hash(registry):
    archive = _zip({"terraform-provider-demo_v1.0.0": b"#!/bin/sh\n"})
    registry(archive)
    path, pin = inst.install("reg/ns/demo", "1.0.0", os_arch=("linux", "amd64"))
    assert path.name == "terraform-provider-demo_v1.0.0" and path.stat().st_mode & 0o100
    assert pin["hashes"] == {"linux_amd64": "sha256:" + hashlib.sha256(archive).hexdigest()}
    again, _ = inst.install("reg/ns/demo", "1.0.0", os_arch=("linux", "amd64"))
    assert again == path  # served from the cache


def test_refuses_archive_not_matching_registry_shasum(registry):
    registry(_zip({"terraform-provider-demo": b"x"}), shasum="0" * 64)
    with pytest.raises(inst.InstallError, match="registry shasum"):
        inst.install("reg/ns/demo", "1.0.0", os_arch=("linux", "amd64"))


def test_refuses_archive_not_listed_in_sha256sums(registry):
    registry(_zip({"terraform-provider-demo": b"x"}), listed_sum="f" * 64)
    with pytest.raises(inst.InstallError, match="SHA256SUMS"):
        inst.install("reg/ns/demo", "1.0.0", os_arch=("linux", "amd64"))


def test_refuses_path_traversal(registry):
    registry(_zip({"../evil": b"x"}))
    with pytest.raises(inst.InstallError, match="unsafe path"):
        inst.install("reg/ns/demo", "1.0.0", os_arch=("linux", "amd64"))


def test_source_must_have_three_parts():
    with pytest.raises(inst.InstallError):
        inst.install("hashicorp/random", "1.0.0")
