"""WP-01: a real Terraform provider binary starts through our go-plugin client
and answers its metadata (07 § WP). Needs network: set
BULDOZ_TEST_REAL_PROVIDERS=1 (CI does). hashicorp/random serves protocol 5
only, like almost every provider, hence the v5 client (05 § Wire protocol)."""

from __future__ import annotations

import os
import tempfile
import time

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


RANDOM_OVERLAY = {
    "kind": "tfrandom", "provider": SOURCE, "launch": {"auto_mtls": False}, "identity_config": [],
    "ownership_codec": {"keys": {"managed_by": "buldoz:managed-by", "stack": "buldoz:stack",
                                 "address": "buldoz:address"},
                        "value_charset": ".", "value_max": 256, "case_sensitive": True},
    "types": {"tfrandom:random_id": {"tf_type": "random_id", "identity": ["id"]}},
}


def test_wp01_plain_backend_starts_from_the_cached_schema(provider_path, tmp_path, monkeypatch):
    """tf-aws.md § Design 2 with a real Go provider: the first start asks the
    schema once and keeps the process as the first instance; the next start
    launches nothing (plain marker, keyed by the zip hash), a lifecycle then
    works on processes never asked for their schema when the provider allows it."""
    from buldoz_engine.backend import BackendClient

    monkeypatch.setenv("BULDOZ_SCHEMA_CACHE", str(tmp_path))
    key = "sha256:" + provider_path.parent.name  # the install directory is named by the zip hash
    first = BackendClient("tfrandom", [str(provider_path)], plain_overlay=RANDOM_OVERLAY, schema_key=key).start()
    try:
        assert first.plain and first._plain.protocol_version == 5
        assert "GetSchema" in first.rpc_log and (tmp_path / f"{provider_path.parent.name}.plain").is_file()
        first.apply("r", {}, op="create", type_name="tfrandom:random_id", desired={"byte_length": 4})
        assert first._plain._spare is None and len(first._plain._instances) == 1  # the schema process, adopted
    finally:
        first.close()

    second = BackendClient("tfrandom", [str(provider_path)], plain_overlay=RANDOM_OVERLAY, schema_key=key)
    began = time.perf_counter()
    second.start()
    started = time.perf_counter() - began
    try:
        assert second._client is None and second.rpc_log == [] and started < 0.5, started
        done = second.apply("r", {}, op="create", type_name="tfrandom:random_id", desired={"byte_length": 4})
        assert len(done.identifier["id"]) >= 6 and done.properties["byte_length"] == 4
        [slot] = second.observe("r", {}, [{"type": "tfrandom:random_id", "by_ids": [done.identifier]}])
        [obs] = slot["observations"]
        assert obs["pid"] == done.pid
        second.apply("r", {}, op="delete", type_name="tfrandom:random_id", identifier=done.identifier,
                     prior={"observed": done.properties})
        optional = second._plain._schema_optional
        assert second.rpc_log.count("GetSchema") == (0 if optional else 2)
    finally:
        second.close()
