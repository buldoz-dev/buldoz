"""go-plugin handshake, both sides, through a real subprocess."""

import base64
import os
import subprocess
import sys
from pathlib import Path

import grpc
import pytest
from cryptography import x509

from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2, tfplugin6_pb2_grpc
from buldoz_plugin.goplugin import (
    MAGIC_COOKIE_KEY,
    MAGIC_COOKIE_VALUE,
    NOT_A_PLUGIN,
    PluginError,
    generate_cert,
    launch,
)

PLUGIN = [sys.executable, str(Path(__file__).with_name("_test_plugin.py"))]


@pytest.mark.parametrize("auto_mtls", [True, False], ids=["automtls", "insecure"])
def test_handshake_call_and_clean_shutdown(auto_mtls):
    client = launch(PLUGIN, auto_mtls=auto_mtls, timeout=20)
    try:
        assert client.protocol_version == 6
        assert client.address.startswith("unix:")
        assert client.health()
        reply = tfplugin6_pb2_grpc.ProviderStub(client.channel).GetMetadata(
            tfplugin6_pb2.GetMetadata.Request(), timeout=5
        )
        assert [r.type_name for r in reply.resources] == ["test_thing"]
        schema = tfplugin6_pb2_grpc.ProviderStub(client.channel).GetProviderSchema(
            tfplugin6_pb2.GetProviderSchema.Request(), timeout=5
        )
        assert schema.provider.version == 1
    finally:
        code = client.shutdown()
    assert code == 0
    assert "plugin starting" in client.stderr_tail()
    socket_path = client.address.removeprefix("unix:")
    assert not os.path.exists(socket_path)


def test_mtls_rejects_a_client_without_the_announced_certificate():
    client = launch(PLUGIN, auto_mtls=True, timeout=20)
    try:
        # A second client that trusts the plugin's certificate but presents
        # another client certificate must be refused by the plugin.
        other_cert, other_key = generate_cert()
        creds = grpc.ssl_channel_credentials(
            root_certificates=client.server_cert_pem, private_key=other_key, certificate_chain=other_cert
        )
        intruder = grpc.secure_channel(
            client.address, creds, options=[("grpc.ssl_target_name_override", "localhost")]
        )
        with pytest.raises(grpc.RpcError):
            tfplugin6_pb2_grpc.ProviderStub(intruder).GetMetadata(tfplugin6_pb2.GetMetadata.Request(), timeout=3)
        intruder.close()
    finally:
        client.shutdown()


def test_server_certificate_field_is_raw_base64_der():
    """go-plugin sends base64.RawStdEncoding(DER) (no padding, no newlines)."""
    cert_pem, _ = generate_cert()
    from buldoz_plugin.goplugin import _pem_from_raw_b64_der, _raw_b64_der

    field = _raw_b64_der(cert_pem)
    assert "=" not in field and "\n" not in field
    der = base64.b64decode(field + "=" * (-len(field) % 4))
    cert = x509.load_der_x509_certificate(der)
    assert cert.subject.rfc4514_string().startswith("O=HashiCorp,CN=localhost") or "CN=localhost" in cert.subject.rfc4514_string()
    assert _pem_from_raw_b64_der(field) == cert_pem


def test_missing_cookie_prints_the_go_plugin_message():
    env = {k: v for k, v in os.environ.items() if k != MAGIC_COOKIE_KEY}
    proc = subprocess.run(PLUGIN, env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 1
    assert proc.stderr.endswith(NOT_A_PLUGIN)
    assert proc.stdout == ""


def test_wrong_cookie_value_is_refused():
    env = dict(os.environ, **{MAGIC_COOKIE_KEY: MAGIC_COOKIE_VALUE[:-1] + "0"})
    proc = subprocess.run(PLUGIN, env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 1


def test_handshake_timeout_kills_the_process():
    with pytest.raises(PluginError, match="timeout while waiting for plugin to start"):
        launch([sys.executable, "-c", "import time; time.sleep(60)"], timeout=1)


def test_unrecognized_handshake_line():
    with pytest.raises(PluginError, match="Unrecognized remote plugin message"):
        launch([sys.executable, "-c", "print('hello world')"], timeout=10)


def test_plugin_exiting_before_handshake_reports_stderr():
    with pytest.raises(PluginError, match="exited before we could connect") as info:
        launch([sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"], timeout=10)
    assert "boom" in info.value.stderr


def test_version_negotiation_picks_the_highest_common_version():
    client = launch([*PLUGIN, "5,6"], versions=(5, 6), timeout=20)
    try:
        assert client.protocol_version == 6
    finally:
        client.shutdown()


def test_no_common_version_fails_on_both_sides():
    with pytest.raises(PluginError, match="exited before we could connect") as info:
        launch([*PLUGIN, "6"], versions=(5,), timeout=10)
    assert "client offered 5" in info.value.stderr
