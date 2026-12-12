"""Offline checks of the pinned-tool installer and of serve()'s client-auth choice."""

from __future__ import annotations

import hashlib
import io
import zipfile

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from buldoz_plugin import tools
from buldoz_plugin.goplugin import _negotiable, generate_cert
from buldoz_plugin.install import InstallError

VERSION = "9.9.9"
ARCHIVE = f"tofu_{VERSION}_linux_amd64.zip"


def _zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def cache(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("BULDOZ_TOFU", raising=False)


def _fetcher(archive: bytes, listed: str | None = None):
    digest = listed or hashlib.sha256(archive).hexdigest()
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        if url.endswith("_SHA256SUMS"):
            return f"{digest}  {ARCHIVE}\n0000  tofu_{VERSION}_darwin_arm64.zip\n".encode()
        assert url.endswith(ARCHIVE)
        return archive

    return fetch, calls


def test_installs_once_when_sums_and_pin_agree():
    archive = _zip({"tofu": b"#!/bin/sh\necho tofu\n", "LICENSE": b"MPL"})
    fetch, calls = _fetcher(archive)
    pin = {"linux_amd64": hashlib.sha256(archive).hexdigest()}
    path = tools.opentofu(VERSION, os_arch=("linux", "amd64"), pinned=pin, fetch=fetch)
    assert path.read_bytes().startswith(b"#!/bin/sh") and path.stat().st_mode & 0o111
    assert tools.opentofu(VERSION, os_arch=("linux", "amd64"), pinned=pin, fetch=fetch) == path
    assert len(calls) == 2  # cached the second time


def test_refuses_a_download_not_matching_the_pin():
    archive = _zip({"tofu": b"x"})
    fetch, _ = _fetcher(archive)
    with pytest.raises(InstallError, match="pin"):
        tools.opentofu(VERSION, os_arch=("linux", "amd64"), pinned={"linux_amd64": "0" * 64}, fetch=fetch)
    assert not (tools.tools_cache() / "opentofu" / VERSION).exists() or not any(
        (tools.tools_cache() / "opentofu" / VERSION).iterdir())


def test_refuses_a_download_not_matching_sha256sums():
    archive = _zip({"tofu": b"x"})
    fetch, _ = _fetcher(archive, listed="f" * 64)
    with pytest.raises(InstallError, match="SHA256SUMS"):
        tools.opentofu(VERSION, os_arch=("linux", "amd64"),
                       pinned={"linux_amd64": hashlib.sha256(archive).hexdigest()}, fetch=fetch)


def test_refuses_path_traversal_and_unpinned_versions():
    archive = _zip({"../evil": b"x", "tofu": b"x"})
    fetch, _ = _fetcher(archive)
    with pytest.raises(InstallError, match="unsafe"):
        tools.opentofu(VERSION, os_arch=("linux", "amd64"),
                       pinned={"linux_amd64": hashlib.sha256(archive).hexdigest()}, fetch=fetch)
    with pytest.raises(InstallError, match="no pinned"):
        tools.opentofu(VERSION, os_arch=("linux", "amd64"), fetch=fetch)


def test_pins_cover_every_supported_platform():
    assert set(tools.OPENTOFU_SHA256) == {"linux_amd64", "linux_arm64", "darwin_amd64", "darwin_arm64"}


def test_explicit_binary_wins(monkeypatch, tmp_path):
    binary = tmp_path / "tofu"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setenv("BULDOZ_TOFU", str(binary))
    assert tools.opentofu() == binary


def _cert(curve: ec.EllipticCurve) -> bytes:
    import datetime

    key = ec.generate_private_key(curve)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + datetime.timedelta(hours=1))
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM)


def test_go_plugin_p521_client_certs_are_not_requested():
    """go-plugin's AutoMTLS client certificate is P-521 (mtls.go): gRPC cannot
    request it, so serve() falls back to server-only TLS on a private socket."""
    assert not _negotiable(_cert(ec.SECP521R1()))
    assert _negotiable(_cert(ec.SECP256R1()))
    assert _negotiable(generate_cert()[0])
