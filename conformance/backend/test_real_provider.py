"""WP-01: a real Terraform provider binary starts through our go-plugin client
and answers its metadata (07 § WP). Needs network: set
BULDOZ_TEST_REAL_PROVIDERS=1 (CI does). hashicorp/random serves protocol 5
only, like almost every provider, hence the v5 client (05 § Wire protocol)."""

from __future__ import annotations

import os
import tempfile

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("BULDOZ_TEST_REAL_PROVIDERS") != "1", reason="BULDOZ_TEST_REAL_PROVIDERS!=1 (needs network)"
)

SOURCE = "registry.opentofu.org/hashicorp/random"
VERSION = "3.6.3"
# Registry shasum of terraform-provider-random_3.6.3_linux_amd64.zip, pinned as a lock file would.
LINUX_AMD64_SHA256 = "sha256:21a15ac74adb8ba499aab989a4248321b51946e5431219b56fc827e565776714"


@pytest.fixture(scope="module")
def provider_path():
    from buldoz_provider.install import current_platform, install

    path, pin = install(SOURCE, VERSION)  # SHA256SUMS signed by OpenTofu's pinned key (needs gpg)
    assert pin["hashes"]["linux_amd64"] == LINUX_AMD64_SHA256  # every platform the registry lists
    key = "_".join(current_platform())
    assert pin["executables"][key].startswith("sha256:")
    again, _ = install(SOURCE, VERSION, expected=pin)  # the cached copy, checked against the pin
    assert again == path
    return path


@pytest.fixture
def socket_dir():
    path = tempfile.mkdtemp(prefix="buldoz-sock-")
    os.chmod(path, 0o700)
    return path


def test_wp01_real_provider_handshake_and_metadata(provider_path, socket_dir):
    from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2 as pb
    from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2_grpc as rpc
    from buldoz_provider.goplugin import launch

    client = launch([str(provider_path)], auto_mtls=False, versions=(5, 6), socket_dir=socket_dir, timeout=30)
    try:
        assert client.protocol_version == 5
        stub = rpc.ProviderStub(client.channel)
        metadata = stub.GetMetadata(pb.GetMetadata.Request(), timeout=30)
        assert {"random_id", "random_password", "random_uuid"} <= {r.type_name for r in metadata.resources}
        schema = stub.GetSchema(pb.GetProviderSchema.Request(), timeout=30)
        names = {a.name for a in schema.resource_schemas["random_id"].block.attributes}
        assert {"byte_length", "hex", "id"} <= names
    finally:
        client.shutdown()


def test_automtls_with_go_provider_fails_as_documented(provider_path, socket_dir):
    """05 § Wire protocol, AutoMTLS caveat: go-plugin's P-521 certificates
    cannot be negotiated by gRPC's TLS stack. If this starts passing, the
    caveat (and the plaintext launch of plain providers) must be revisited."""
    from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2 as pb
    from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2_grpc as rpc
    from buldoz_provider.goplugin import PluginError, launch

    with pytest.raises((PluginError, Exception)) as excinfo:
        client = launch([str(provider_path)], auto_mtls=True, versions=(5, 6), socket_dir=socket_dir, timeout=30)
        try:
            rpc.ProviderStub(client.channel).GetMetadata(pb.GetMetadata.Request(), timeout=10)
        finally:
            client.kill()
    assert "connect" in str(excinfo.value).lower() or "handshake" in str(excinfo.value).lower()
