"""The fake provider: a go-plugin process serving ``buldoz.v1.Extension``
and the tfplugin6 surface, forwarding everything to the fake cloud daemon
(docs/plan/step4-wire-protocol.md).

    BULDOZ_FAKE_SOCKET=<daemon socket> python -m buldoz_fake.provider

Both surfaces are buldoz-python's registry-driven ones
(``buldoz_provider.extension``, ``buldoz_provider.plain``); the daemon's
``cloud.*`` operations (PROTOCOL.md) are their cloud operation API. What is
the fake's own: the daemon connection, ``Describe``, the pid format.

The provider is stateless (05: no hidden state) except the credentials it is
handed per phase (``UpdateCredentials``), kept in memory only. Values cross
the wire as JSON (``JsonValue``); see PROVIDER.md for the mapping choices.

When the daemon's ``extension`` flag is off, every Extension RPC answers gRPC
``UNIMPLEMENTED``: the provider then looks like a plain Terraform provider
(07 § Plain-provider mode). The plain tfplugin6 surface (plain.py) always
works, whatever the flag says.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import grpc

from buldoz_provider.extension import (  # noqa: F401 - re-exported for tests and tools
    CODECS,
    PHASE_NAMES,
    CloudSession,
    error_pb,
    from_jv,
    instance_of,
    jv,
)
from buldoz_provider.extension import Extension as _RegistryExtension
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2_grpc
from buldoz_provider.goplugin import serve

from .client import FakeCloudClient
from .plain import Provider, tf_schema, tf_type_name  # noqa: F401 - plain tfplugin6 surface (4b)
from .registry import FakeRegistry, TypeSpec

SOCKET_ENV = "BULDOZ_FAKE_SOCKET"
REGISTRY_ENV = "BULDOZ_FAKE_REGISTRY"
# Benchmarks (bench/): JSON overriding the declared concurrency, e.g.
# {"max_inflight": 64, "rates_per_second": {}} (no rate limit).
CONCURRENCY_ENV = "BULDOZ_FAKE_CONCURRENCY"
DEFAULT_CONCURRENCY = {"max_inflight": 32, "rates_per_second": {"fake:mutate": 50.0, "fake:read": 200.0}}
DEFAULT_REGISTRY = Path(__file__).resolve().parents[4] / "docs" / "specs" / "m0" / "fake-registry"


def pid_for(spec: TypeSpec, instance: dict[str, Any], identifier: dict[str, Any]) -> str:
    """Same format as the daemon (cloud.make_pid)."""
    from .cloud import make_pid  # the cloud module is the daemon's: not imported at provider start

    region = "-" if spec.global_location else instance["region"]
    return make_pid(instance.get("partition", "fake"), instance["account"], region, spec.name, identifier)


def identifier_from_pid(spec: TypeSpec, pid: str) -> dict[str, Any]:
    return json.loads(pid.split(f"/{spec.name}/", 1)[1])


class Extension(_RegistryExtension):
    """The registry-driven Extension over the daemon (one connection per thread)."""

    default_partition = "fake"

    def __init__(self, socket_path: str, registry: FakeRegistry, index: dict[str, str]):
        super().__init__(registry, index)
        self._socket = socket_path
        self._local = threading.local()

    def _client(self) -> FakeCloudClient:
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._local.client = FakeCloudClient(self._socket, timeout=None)
        return client

    def pid_for(self, spec: TypeSpec, instance: dict[str, Any], identifier: dict[str, Any]) -> str:
        return pid_for(spec, instance, identifier)

    def identifier_from_pid(self, spec: TypeSpec, pid: str) -> dict[str, Any]:
        return identifier_from_pid(spec, pid)

    def Describe(self, request, context):  # noqa: N802
        self._gate(context)
        owned_types = bool(self._cloud().cloud("config").get("owned_types"))
        families = pb.OpFamilies(by_op={"create": "fake:mutate", "update": "fake:mutate",
                                        "delete": "fake:mutate", "observe": "fake:read"})
        return pb.DescribeResponse(
            kind="fake",
            contract=1,
            config_schema=jv({
                "type": "object", "required": ["account", "region"], "additionalProperties": False,
                "properties": {"partition": {"type": "string"}, "account": {"type": "string"},
                               "region": {"type": "string"}},
            }),
            identity_config=["partition", "account", "region"],
            types={name: pb.TypeInfo(registry_entry_hash=h) for name, h in sorted(self._index.items())},
            capabilities=pb.Capabilities(events=True, lro=True, unowned_since=True, put_secret=True,
                                         sink_schemes=["ssm", "secretsmanager"], kek_schemes=["kms"],
                                         owned_types=owned_types),
            ownership_codec=self._codec(None),  # default; per instance: WhoAmI
            pid_format="fake/<partition>/<account>/<region|->/<type>/<JCS of the primary identifier>",
            concurrency=pb.Concurrency(**_concurrency(), op_family={name: families for name in self._index}),
        )


def _concurrency() -> dict[str, Any]:
    return {**DEFAULT_CONCURRENCY, **json.loads(os.environ.get(CONCURRENCY_ENV) or "{}")}


# --------------------------------------------------------------------------- main


def main() -> int:
    socket_path = os.environ.get(SOCKET_ENV)
    if not socket_path:
        sys.stderr.write(f"{SOCKET_ENV} must name the fake cloud daemon's socket\n")
        return 1
    bundle = Path(os.environ.get(REGISTRY_ENV) or DEFAULT_REGISTRY)
    registry = FakeRegistry(bundle)
    index = json.loads((bundle / "index.json").read_text("utf-8"))
    index = index.get("types", index)

    def register(server: grpc.Server) -> None:
        pb_grpc.add_ExtensionServicer_to_server(Extension(socket_path, registry, index), server)
        tfplugin6_pb2_grpc.add_ProviderServicer_to_server(Provider(registry, socket_path), server)

    return serve(register)


if __name__ == "__main__":
    sys.exit(main())
