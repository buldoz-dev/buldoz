"""HashiCorp go-plugin handshake, both sides (docs/specs/m0/05-backend.md § Wire protocol).

Every provider, Buldoz's or Terraform's, is a separate process started by
the engine and reached over gRPC. go-plugin fixes how the two meet:

1. The client (engine) starts the plugin with environment variables: the
   magic cookie, the protocol versions it accepts, and, with AutoMTLS, its
   own certificate.
2. The plugin checks the cookie, listens on a fresh Unix socket, and prints
   one line on stdout: ``CORE|APP|NETWORK|ADDRESS|PROTOCOL|SERVER_CERT``,
   e.g. ``1|6|unix|/tmp/plugin123|grpc|MIIB...``.
3. The client parses the line and dials the address over gRPC, mutually
   authenticated with the two self-signed certificates.
4. The client ends the session with ``plugin.GRPCController/Shutdown``.

Sources for each detail (hashicorp/go-plugin, commit 415e29b9, 2026-11-02,
and hashicorp/terraform-plugin-go):
- cookie key/value: terraform-plugin-go ``tfprotov6/tf6server/server.go``
  (``HandshakeConfig``); the "This binary is a plugin" message and exit
  code 1: go-plugin ``server.go`` (``Serve``).
- core protocol version 1, line format, ``PLUGIN_PROTOCOL_VERSIONS``
  negotiation, socket from ``os.CreateTemp(PLUGIN_UNIX_SOCKET_DIR, "plugin")``:
  go-plugin ``server.go`` (``CoreProtocolVersion``, ``protocolVersion``,
  ``serverListener_unix``).
- AutoMTLS: client sets ``PLUGIN_CLIENT_CERT`` (PEM) — go-plugin ``client.go``
  (``Start``); server answers with its leaf certificate as base64
  ``RawStdEncoding`` (no padding) of the DER — ``server.go``; client loads it
  as root CA and verifies ``ServerName: "localhost"`` — ``client.go``
  (``loadServerCert``). Certificates: self-signed CA, CN/DNS ``localhost``,
  client+server EKU — go-plugin ``mtls.go``.

Deviation (measured): go-plugin generates ECDSA **P-521** keys, but gRPC's
TLS stack (BoringSSL) has no common signature algorithm for them
(``NO_COMMON_SIGNATURE_ALGORITHMS``). Our certificates use **P-256**, which
Go clients and servers accept. Consequence: this client cannot complete
AutoMTLS with a *Go* plugin (its server key is P-521); launch Terraform
providers with ``auto_mtls=False`` and a private ``socket_dir`` (mode 0700)
instead — go-plugin servers serve plaintext when ``PLUGIN_CLIENT_CERT`` is
absent.

The same limit bites the other way when a Go client (Terraform, OpenTofu)
launches *our* plugin: its P-521 client certificate cannot be requested by
gRPC's server (Go then sends none: ``PEER_DID_NOT_RETURN_A_CERTIFICATE``).
``serve`` then keeps TLS with its own certificate (the client still verifies
the server) but drops client authentication, and puts the socket in a fresh
mode-0700 directory so only the same user can connect to it (measured with
OpenTofu 1.13, step 4c, WP-08).
- services every server registers: gRPC health (service ``plugin``,
  SERVING), ``plugin.GRPCBroker``, ``plugin.GRPCController``,
  ``plugin.GRPCStdio`` — go-plugin ``grpc_server.go``.
"""

from __future__ import annotations

import base64
import datetime
import os
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from concurrent import futures
from dataclasses import dataclass, field

import grpc
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

from .gen.goplugin import (
    grpc_broker_pb2_grpc,
    grpc_controller_pb2,
    grpc_controller_pb2_grpc,
    grpc_stdio_pb2_grpc,
)

__all__ = [
    "APP_PROTOCOL_VERSION",
    "CORE_PROTOCOL_VERSION",
    "MAGIC_COOKIE_KEY",
    "MAGIC_COOKIE_VALUE",
    "PluginClient",
    "PluginError",
    "generate_cert",
    "launch",
    "serve",
]

MAGIC_COOKIE_KEY = "TF_PLUGIN_MAGIC_COOKIE"
MAGIC_COOKIE_VALUE = "d602bf8f470bc67ca7faa0386276bbdd4330efaf76d1a219cb4d6991ca9872b2"
CORE_PROTOCOL_VERSION = 1
APP_PROTOCOL_VERSION = 6  # tfplugin6
HEALTH_SERVICE = "plugin"  # go-plugin GRPCServiceName

NOT_A_PLUGIN = (
    "This binary is a plugin. These are not meant to be executed directly.\n"
    "Please execute the program that consumes these plugins, which will\n"
    "load any plugins automatically\n"
)


class PluginError(RuntimeError):
    """The plugin could not be started or reached; ``stderr`` holds its last output."""

    def __init__(self, message: str, stderr: str = ""):
        super().__init__(message + (f"\n--- plugin stderr ---\n{stderr}" if stderr else ""))
        self.stderr = stderr


# --------------------------------------------------------------------------- certificates


def generate_cert() -> tuple[bytes, bytes]:
    """(certificate PEM, private key PEM), like go-plugin ``generateCert`` but
    on P-256 (see the module docstring: BoringSSL refuses P-521)."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "HashiCorp"),
        ]
    )
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(int.from_bytes(secrets.token_bytes(16), "big"))
        .not_valid_before(now - datetime.timedelta(seconds=30))
        .not_valid_after(now + datetime.timedelta(hours=262980))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=True,
                key_cert_sign=True,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,  # "EC PRIVATE KEY", as go-plugin
        serialization.NoEncryption(),
    )
    return cert_pem, key_pem


def _raw_b64_der(cert_pem: bytes) -> str:
    der = x509.load_pem_x509_certificate(cert_pem).public_bytes(serialization.Encoding.DER)
    return base64.b64encode(der).decode().rstrip("=")  # Go base64.RawStdEncoding


def _pem_from_raw_b64_der(text: str) -> bytes:
    der = base64.b64decode(text + "=" * (-len(text) % 4))
    return x509.load_der_x509_certificate(der).public_bytes(serialization.Encoding.PEM)


# --------------------------------------------------------------------------- server side


class _Controller(grpc_controller_pb2_grpc.GRPCControllerServicer):
    def __init__(self, stop: threading.Event):
        self._stop = stop

    def Shutdown(self, request, context):  # noqa: N802 - gRPC method name
        self._stop.set()
        return grpc_controller_pb2.Empty()


class _Stdio(grpc_stdio_pb2_grpc.GRPCStdioServicer):
    """Stdio is not mirrored: the stream stays open, empty, until shutdown."""

    def __init__(self, stop: threading.Event):
        self._stop = stop

    def StreamStdio(self, request, context):  # noqa: N802
        self._stop.wait()
        return iter(())


class _Broker(grpc_broker_pb2_grpc.GRPCBrokerServicer):
    """No sub-plugins are brokered; the stream is accepted and drained."""

    def StartStream(self, request_iterator, context):  # noqa: N802
        for _ in request_iterator:
            pass
        return iter(())


def _negotiate(supported: Sequence[int]) -> int | None:
    offered = os.environ.get("PLUGIN_PROTOCOL_VERSIONS")
    if not offered:
        return max(supported)
    client = sorted({int(v) for v in offered.split(",") if v.strip().isdigit()}, reverse=True)
    for version in client:
        if version in supported:
            return version
    return None


def serve(
    register: Callable[[grpc.Server], None],
    *,
    versions: Sequence[int] = (APP_PROTOCOL_VERSION,),
    max_workers: int = 32,
) -> int:
    """Run a plugin server until the client calls Shutdown. Returns the exit
    code (call ``sys.exit(serve(...))`` from the plugin's ``main``).

    ``register(server)`` adds the plugin's own services (tfplugin6.Provider,
    buldoz.v1.Extension) to the gRPC server.
    """
    if os.environ.get(MAGIC_COOKIE_KEY) != MAGIC_COOKIE_VALUE:
        sys.stderr.write(NOT_A_PLUGIN)
        return 1
    version = _negotiate(versions)
    if version is None:
        sys.stderr.write(
            f"plugin speaks protocol versions {list(versions)}, client offered "
            f"{os.environ.get('PLUGIN_PROTOCOL_VERSIONS')}\n"
        )
        return 1

    socket_dir = os.environ.get("PLUGIN_UNIX_SOCKET_DIR") or tempfile.gettempdir()
    client_cert = os.environ.get("PLUGIN_CLIENT_CERT", "")
    client_auth = bool(client_cert) and _negotiable(client_cert.encode())
    private_dir = None
    if client_cert and not client_auth:
        private_dir = tempfile.mkdtemp(prefix="plugin", dir=socket_dir)  # mode 0700
        socket_dir = private_dir
    fd, path = tempfile.mkstemp(prefix="plugin", dir=socket_dir)
    os.close(fd)
    os.unlink(path)

    stop = threading.Event()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=max_workers))
    health_servicer = health.HealthServicer()
    health_servicer.set(HEALTH_SERVICE, health_pb2.HealthCheckResponse.SERVING)
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)
    grpc_broker_pb2_grpc.add_GRPCBrokerServicer_to_server(_Broker(), server)
    grpc_controller_pb2_grpc.add_GRPCControllerServicer_to_server(_Controller(stop), server)
    grpc_stdio_pb2_grpc.add_GRPCStdioServicer_to_server(_Stdio(stop), server)
    register(server)

    server_cert_field = ""
    if client_cert:
        cert_pem, key_pem = generate_cert()
        if client_auth:
            credentials = grpc.ssl_server_credentials(
                [(key_pem, cert_pem)], root_certificates=client_cert.encode(), require_client_auth=True
            )
        else:  # see "Deviation" above: server-authenticated TLS on a private socket
            credentials = grpc.ssl_server_credentials([(key_pem, cert_pem)])
        server.add_secure_port(f"unix:{path}", credentials)
        server_cert_field = _raw_b64_der(cert_pem)
    else:
        server.add_insecure_port(f"unix:{path}")
    server.start()

    # The handshake line is the only thing the plugin writes on stdout; later
    # prints go to stderr so they cannot confuse the client.
    sys.stdout.write(f"{CORE_PROTOCOL_VERSION}|{version}|unix|{path}|grpc|{server_cert_field}\n")
    sys.stdout.flush()
    sys.stdout = sys.stderr

    stop.wait()
    server.stop(grace=1).wait()
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    if private_dir:
        try:
            os.rmdir(private_dir)
        except OSError:
            pass
    return 0


def _negotiable(cert_pem: bytes) -> bool:
    """Can gRPC's TLS stack request and verify this client certificate? Not an
    ECDSA P-521 one (go-plugin's choice); P-256/P-384 ECDSA and RSA are fine."""
    try:
        key = x509.load_pem_x509_certificate(cert_pem).public_key()
    except ValueError:
        return True  # let the TLS stack refuse it as before
    return not (isinstance(key, ec.EllipticCurvePublicKey) and key.curve.name not in ("secp256r1", "secp384r1"))


# --------------------------------------------------------------------------- client side


@dataclass
class PluginClient:
    """A started plugin: its process and an authenticated gRPC channel."""

    process: subprocess.Popen
    channel: grpc.Channel
    protocol_version: int
    address: str
    server_cert_pem: bytes | None = None  # AutoMTLS: the certificate the plugin announced
    _stderr: deque = field(default_factory=lambda: deque(maxlen=200), repr=False)

    def stderr_tail(self) -> str:
        return "".join(self._stderr)

    def health(self, timeout: float = 5.0) -> bool:
        stub = health_pb2_grpc.HealthStub(self.channel)
        reply = stub.Check(health_pb2.HealthCheckRequest(service=HEALTH_SERVICE), timeout=timeout)
        return reply.status == health_pb2.HealthCheckResponse.SERVING

    def shutdown(self, timeout: float = 5.0) -> int:
        """Ask the plugin to stop (GRPCController.Shutdown), then wait, then kill."""
        if self.process.poll() is None:
            try:
                grpc_controller_pb2_grpc.GRPCControllerStub(self.channel).Shutdown(
                    grpc_controller_pb2.Empty(), timeout=timeout
                )
            except grpc.RpcError:
                pass  # the server may close the connection while answering
        self.channel.close()
        try:
            return self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            return self.process.wait()

    def kill(self) -> None:
        self.channel.close()
        self.process.kill()
        self.process.wait()

    def __enter__(self) -> PluginClient:
        return self

    def __exit__(self, *exc) -> None:
        self.shutdown()


def launch(
    command: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    versions: Iterable[int] = (APP_PROTOCOL_VERSION,),
    auto_mtls: bool = True,
    timeout: float = 30.0,
    socket_dir: str | None = None,
) -> PluginClient:
    """Start a plugin and complete the go-plugin handshake (client side)."""
    versions = sorted(set(versions))
    child_env = dict(os.environ if env is None else env)
    child_env.update(
        {
            MAGIC_COOKIE_KEY: MAGIC_COOKIE_VALUE,
            "PLUGIN_MIN_PORT": "10000",  # go-plugin client defaults (client.go)
            "PLUGIN_MAX_PORT": "25000",
            "PLUGIN_PROTOCOL_VERSIONS": ",".join(str(v) for v in versions),
        }
    )
    if socket_dir:
        child_env["PLUGIN_UNIX_SOCKET_DIR"] = socket_dir
    client_cert = client_key = None
    if auto_mtls:
        client_cert, client_key = generate_cert()
        child_env["PLUGIN_CLIENT_CERT"] = client_cert.decode()

    process = subprocess.Popen(
        list(command), env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    stderr_tail: deque = deque(maxlen=200)
    lines: queue.Queue[str | None] = queue.Queue()

    def pump_stdout() -> None:
        for raw in process.stdout:  # type: ignore[union-attr]
            lines.put(raw.decode("utf-8", "replace"))
        lines.put(None)

    def pump_stderr() -> None:
        for raw in process.stderr:  # type: ignore[union-attr]
            stderr_tail.append(raw.decode("utf-8", "replace"))

    threading.Thread(target=pump_stdout, daemon=True).start()
    threading.Thread(target=pump_stderr, daemon=True).start()

    def fail(message: str) -> PluginError:
        if process.poll() is None:
            process.kill()
            process.wait()
        return PluginError(message, "".join(stderr_tail))

    try:
        line = lines.get(timeout=timeout)
    except queue.Empty:
        raise fail(f"timeout while waiting for plugin to start ({timeout}s)") from None
    if line is None:
        process.wait()
        raise fail(f"plugin exited before we could connect (exit code {process.returncode})")

    parts = line.strip().split("|")
    if len(parts) < 4:
        raise fail(f"Unrecognized remote plugin message: {line.strip()}")
    if parts[0] != str(CORE_PROTOCOL_VERSION):
        raise fail(f"incompatible core API version with plugin: {parts[0]} (expected {CORE_PROTOCOL_VERSION})")
    if not parts[1].isdigit() or int(parts[1]) not in versions:
        raise fail(f"Incompatible API version with plugin. Plugin version: {parts[1]}, client versions: {versions}")
    network, address = parts[2], parts[3]
    protocol = parts[4] if len(parts) > 4 else "netrpc"
    if protocol != "grpc":
        raise fail(f"plugin speaks {protocol!r}, only grpc is supported")
    if network == "unix":
        target = f"unix:{address}"
    elif network == "tcp":
        target = address
    else:
        raise fail(f"unknown address type: {network}")

    options = [("grpc.max_receive_message_length", 256 * 1024 * 1024)]
    server_cert = parts[5] if len(parts) > 5 else ""
    server_cert_pem = None
    if auto_mtls:
        if not server_cert:
            raise fail("plugin did not negotiate AutoMTLS (no server certificate in the handshake)")
        server_cert_pem = _pem_from_raw_b64_der(server_cert)
        credentials = grpc.ssl_channel_credentials(
            root_certificates=server_cert_pem,
            private_key=client_key,
            certificate_chain=client_cert,
        )
        options.append(("grpc.ssl_target_name_override", "localhost"))
        channel = grpc.secure_channel(target, credentials, options=options)
    else:
        channel = grpc.insecure_channel(target, options=options)

    try:
        grpc.channel_ready_future(channel).result(timeout=timeout)
    except grpc.FutureTimeoutError:
        channel.close()
        raise fail(f"could not connect to plugin at {target}") from None

    client = PluginClient(process, channel, int(parts[1]), target, server_cert_pem)
    client._stderr = stderr_tail
    threading.Thread(target=lambda: [None for _ in iter(lambda: lines.get(), None)], daemon=True).start()
    return client
