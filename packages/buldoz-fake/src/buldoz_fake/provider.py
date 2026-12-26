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

Functions (20, FN3): the fake's declared functions (functions.py) are
served on both surfaces — ``Describe.functions`` with each entry's hash (or
the ``control.functions`` override), ``CallFunctions`` — before and without
any credentials; the ``impure`` control makes the named ones answer
differently at every call. ``BULDOZ_FAKE_PLAIN_PROTOCOL=5``: the plain
surface is served as tfplugin5 (``buldoz_provider.tfplugin5.v5_servicer``),
the handshake offers protocol 5 only — a protocol-5 Terraform provider
(FN-10).

Permissions (18, proposal; M7.2): the capability is served unless
``control.permissions`` hides it (or its render / check); the answers map
each call the SDK makes to the fake's actions and resources (permissions.py),
with the ownership conditions of tagged types; the ``fake-document`` render
is the neutral list as statements; the check is the daemon's ``simulate``.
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
from buldoz_provider.functions import Function
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2_grpc
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2_grpc
from buldoz_provider.goplugin import serve
from buldoz_provider.permissions import CONDITION_KINDS_PB, marker_conditions

from . import permissions as perm
from .client import FakeCloudClient
from .functions import fake_functions, impure
from .plain import Provider, tf_schema, tf_type_name  # noqa: F401 - plain tfplugin6 surface (4b)
from .registry import FakeRegistry, TypeSpec

SOCKET_ENV = "BULDOZ_FAKE_SOCKET"
REGISTRY_ENV = "BULDOZ_FAKE_REGISTRY"
PLAIN_PROTOCOL_ENV = "BULDOZ_FAKE_PLAIN_PROTOCOL"  # "5": the plain surface speaks tfplugin5 only (FN-10)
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
        super().__init__(registry, index, functions=fake_functions())
        self._socket = socket_path
        self._local = threading.local()
        self._per_call = threading.local()  # what one Permissions call reads once (config, codecs)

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
        config = self._cloud().cloud("config")
        owned_types = bool(config.get("owned_types"))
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
                                         owned_types=owned_types,
                                         # 05 § observe, silence timeout: the SDK sends Progress per call
                                         observe_progress=bool(config.get("observe_progress", True)),
                                         permissions=self._capability_of(config)),
            ownership_codec=self._codec(None),  # default; per instance: WhoAmI
            pid_format="fake/<partition>/<account>/<region|->/<type>/<JCS of the primary identifier>",
            concurrency=pb.Concurrency(**_concurrency(), op_family={name: families for name in self._index}),
            functions=self._functions_of(config),
        )

    # -- functions (20, FN3) --------------------------------------------------------------

    def _functions_of(self, config: dict[str, Any]) -> dict[str, pb.FunctionInfo]:
        """Each declared function with its entry's hash, or the one
        ``control.functions(hashes=…)`` names (FN-11)."""
        out = self.describe_functions()
        for ref, other in (config.get("function_hashes") or {}).items():
            if ref in out:
                out[ref] = pb.FunctionInfo(registry_entry_hash=other)
        return out

    def CallFunctions(self, request, context):  # noqa: N802
        self._per_call.functions = self._cloud().cloud("config")  # the impure control, read once per batch
        try:
            return super().CallFunctions(request, context)
        finally:
            self._per_call.functions = None

    def call_function(self, function: Function, args: list[Any]) -> Any:
        result = super().call_function(function, args)
        names = (getattr(self._per_call, "functions", None) or {}).get("impure_functions") or []
        return impure(result) if function.ref.split("::", 1)[1] in names else result


    # -- permissions (18, M7.2) -------------------------------------------------------

    @staticmethod
    def _capability_of(config: dict[str, Any]) -> pb.PermissionsCapability | None:
        mode = config.get("permissions", "on")
        if mode == "off":
            return None
        return pb.PermissionsCapability(requirements=True,
                                        render_formats=[] if mode == "render_off" else [perm.FORMAT],
                                        check=mode != "check_off",
                                        condition_kinds=[CONDITION_KINDS_PB[k] for k in perm.CONDITION_KINDS])

    def permissions_capability(self, instance=None):
        return self._capability_of(self._cloud().cloud("config", **({"instance": instance} if instance else {})))

    def Permissions(self, request, context):  # noqa: N802
        """The SDK's loop, with the cloud's config read once per call, not per
        query (M7.3: a plan of 1,000 creates asks ~4,000 queries)."""
        self._per_call.config = {}
        try:
            return super().Permissions(request, context)
        finally:
            self._per_call.config = None

    def _config_once(self, instance: dict[str, Any] | None = None) -> dict[str, Any]:
        cache = getattr(self._per_call, "config", None)
        key = json.dumps(instance, sort_keys=True)
        if cache is None:
            return self._cloud().cloud("config", **({"instance": instance} if instance else {}))
        if key not in cache:
            cache[key] = self._cloud().cloud("config", **({"instance": instance} if instance else {}))
        return cache[key]

    def _codec_once(self, instance: dict[str, Any] | None) -> Any:
        if getattr(self._per_call, "config", None) is None:
            return self._codec(instance)
        key = "codec:" + json.dumps(instance, sort_keys=True)
        if key not in self._per_call.config:
            self._per_call.config[key] = self._codec(instance)
        return self._per_call.config[key]

    def permission_requirements(self, spec, query, instance):
        out = super().permission_requirements(spec, query, instance)
        inject = self._config_once().get("permissions_inject")
        if out is not None and inject and inject.get("phase") == query.phase:  # control.permissions(inject=…)
            out = [*out, {"resource": {"any": True}, "conditions": [], "certainty": "always", "contingent": False,
                          "labels": ["write"], "note": "injected (control.permissions)", **inject}]
        return out

    def call_requirements(self, spec, call, query, instance):
        account = str(instance.get("account", ""))
        if spec is None:
            resource = {"exact": query.uri} if call.target == "uri" and query.uri else {"any": True}
            conditions = [{"kind": "native", "key": perm.CONTEXT_KEY + k, "operator": "StringEquals",
                           "values": [v]} for k, v in sorted(query.context.items())]
            return [{"action": perm.UNTYPED[call.op], "resource": resource,
                     "conditions": conditions if call.op in ("kms_wrap", "kms_unwrap") else []}]
        if call.target == "type":  # lists: any; the reads of every object: the type
            resource = {"any": True} if call.op in ("list", "find_by_token") else {
                "pattern": perm.type_pattern(spec, account)}
        else:
            resource = perm.identity_pattern(spec, account, query.identifier, query.desired)
        conditions = []
        if spec.tag_property:
            codec = self._codec_once(instance).keys
            conditions = marker_conditions(call, query, [codec.managed_by, codec.stack, codec.address],
                                           codec.managed_by)
        out = []
        for action, when in perm.actions(spec, call.op, step=call.step, selector=call.selector,
                                         values=query.desired):
            req = {"action": action, "resource": resource, "conditions": conditions}
            if when:
                req.update(certainty="conditional", note=f"{call.note} ({when})")
            out.append(req)
        return out

    def render_permission_documents(self, requirements, request):
        guard: list[str] = []
        if request.guard_markers:  # the ownership marker keys of this instance's codec
            keys = self._codec(self._instance(request.backend)).keys
            guard = [keys.managed_by, keys.stack]
        rendered = perm.render(requirements, name_prefix=request.name_prefix, scope_tags=request.scope_tags,
                               max_size=request.max_document_size, guard_keys=guard)
        return pb.RenderPermissionDocumentsResponse(
            documents=[pb.PermissionDocument(name=d["name"], media_type=d["media_type"],
                                             content=d["content"].encode("utf-8"),
                                             requirement_indexes=d["requirement_indexes"])
                       for d in rendered["documents"]],
            not_rendered=[pb.RenderPermissionDocumentsResponse.NotRendered(**n) for n in rendered["not_rendered"]],
            warnings=[pb.RenderPermissionDocumentsResponse.Warning(**w) for w in rendered["warnings"]])

    def check_permissions(self, principal, requirements, cloud, request):
        out = cloud.cloud("simulate", principal=principal, requirements=requirements)
        result = pb.CheckPermissionsResponse.Result
        decisions = {"allowed": result.ALLOWED, "denied": result.DENIED, "unknown": result.UNKNOWN}
        denied_by = {"not_granted": result.NOT_GRANTED, "explicit_deny": result.EXPLICIT_DENY,
                     "boundary": result.BOUNDARY, "organization": result.ORGANIZATION,
                     "resource_policy": result.RESOURCE_POLICY}
        return pb.CheckPermissionsResponse(evaluated_principal=out["principal"], results=[
            result(requirement_index=r["index"], decision=decisions[r["decision"]],
                   denied_by=denied_by.get(r.get("denied_by") or "", result.DENIED_BY_UNSPECIFIED),
                   reason=r.get("reason", ""), matched=r.get("matched", ""),
                   missing_context=r.get("missing_context") or [])
            for r in out["results"]])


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
    index = {k: v for k, v in index.get("types", index).items() if k in registry.types}  # no function refs (20)
    protocol = 5 if os.environ.get(PLAIN_PROTOCOL_ENV) == "5" else 6

    def register(server: grpc.Server) -> None:
        pb_grpc.add_ExtensionServicer_to_server(Extension(socket_path, registry, index), server)
        plain = Provider(registry, socket_path)
        if protocol == 5:
            from buldoz_provider.tfplugin5 import v5_servicer

            tfplugin5_pb2_grpc.add_ProviderServicer_to_server(v5_servicer(plain), server)
        else:
            tfplugin6_pb2_grpc.add_ProviderServicer_to_server(plain, server)

    return serve(register, versions=(protocol,))


if __name__ == "__main__":
    sys.exit(main())
