"""The fake provider: a go-plugin process serving ``buldoz.v1.Extension``
and the tfplugin6 surface, forwarding everything to the fake cloud daemon
(docs/plan/step4-wire-protocol.md).

    BULDOZ_FAKE_SOCKET=<daemon socket> python -m buldoz_fake.provider

The provider is stateless (05: no hidden state) except the credentials it is
handed per phase (``UpdateCredentials``), kept in memory only. Values cross
the wire as JSON (``JsonValue``); see PROVIDER.md for the mapping choices.

When the daemon's ``extension`` flag is off, every Extension RPC answers gRPC
``UNIMPLEMENTED``: the provider then looks like a plain Terraform provider
(07 § Plain-provider mode). The plain tfplugin6 surface (plain.py) always
works, whatever the flag says.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import grpc
from google.protobuf import duration_pb2, timestamp_pb2

from buldoz_plugin.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_plugin.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from buldoz_plugin.gen.tfplugin6 import tfplugin6_pb2_grpc
from buldoz_plugin.goplugin import serve

from .client import CloudError, FakeCloudClient
from .cloud import make_pid
from .plain import Provider, tf_schema, tf_type_name  # noqa: F401 - plain tfplugin6 surface (4b)
from .registry import FakeRegistry, TypeSpec
from .tags import tag_map, tags_in_format, tags_list

SOCKET_ENV = "BULDOZ_FAKE_SOCKET"
REGISTRY_ENV = "BULDOZ_FAKE_REGISTRY"
DEFAULT_REGISTRY = Path(__file__).resolve().parents[4] / "docs" / "specs" / "m0" / "fake-registry"

# 05 error taxonomy (daemon class names) → proto enum.
ERROR_CLASSES = {
    "Transient": pb.Error.TRANSIENT,
    "Throttled": pb.Error.THROTTLED,
    "AlreadyExists": pb.Error.ALREADY_EXISTS,
    "PreconditionFailed": pb.Error.PRECONDITION_FAILED,
    "DependencyViolation": pb.Error.DEPENDENCY_VIOLATION,
    "OperationInProgress": pb.Error.OPERATION_IN_PROGRESS,
    "NotFound": pb.Error.NOT_FOUND,
    "Invalid": pb.Error.INVALID,
    "Forbidden": pb.Error.FORBIDDEN,
    "QuotaExceeded": pb.Error.QUOTA_EXCEEDED,
    "Fatal": pb.Error.FATAL,
}

# Ownership codecs of the daemon's tag profiles (03 § Ownership codec per backend).
CODECS = {
    "aws": ("buldoz:", r"[\p{L}\p{Z}\p{N}_.:/=+\-@]", 256, True),
    "azure": ("buldoz:", r"[\s\S]", 256, True),  # values: any character (names exclude <>%&\?/)
    "gcp": ("buldoz-", r"[a-z0-9_-]", 63, False),
}


# --------------------------------------------------------------------------- helpers


def jv(value: Any) -> pb.JsonValue:
    return pb.JsonValue(json=json.dumps(value, ensure_ascii=False).encode("utf-8"))


def from_jv(value: pb.JsonValue) -> Any:
    return json.loads(value.json) if value.json else None


def path_of(*names: str) -> pb.AttributePath:
    return pb.AttributePath(steps=[pb.AttributePath.Step(attribute_name=n) for n in names])


def ts(seconds: float) -> timestamp_pb2.Timestamp:
    out = timestamp_pb2.Timestamp()
    out.FromNanoseconds(int(seconds * 1e9))
    return out


def error_pb(exc: CloudError) -> pb.Error:
    err = pb.Error(
        **{"class": ERROR_CLASSES.get(exc.error_class or "", pb.Error.FATAL)},
        message=exc.message or "",
        raw=pb.Error.Raw(code=exc.code or "", message=exc.message or ""),
    )
    if exc.retry_after:
        err.retry_after.CopyFrom(duration_pb2.Duration(nanos=int((exc.retry_after % 1) * 1e9),
                                                       seconds=int(exc.retry_after)))
    # Expired credentials: the engine refreshes the phase's credentials and
    # retries once (10 § Expiry, 05 § Error taxonomy).
    if (exc.code or "") in EXPIRED_CREDENTIAL_CODES:
        err.refresh_credentials = True
    return err


EXPIRED_CREDENTIAL_CODES = frozenset({"ExpiredToken", "ExpiredTokenException", "RequestExpired"})


def instance_of(backend: pb.BackendConfig) -> dict[str, Any]:
    config = from_jv(backend.config) or {}
    return {k: config[k] for k in ("partition", "account", "region") if k in config}


def pid_for(spec: TypeSpec, instance: dict[str, Any], identifier: dict[str, Any]) -> str:
    """Same format as the daemon (cloud.make_pid)."""
    region = "-" if spec.global_location else instance["region"]
    return make_pid(instance.get("partition", "fake"), instance["account"], region, spec.name, identifier)


def identifier_from_pid(spec: TypeSpec, pid: str) -> dict[str, Any]:
    return json.loads(pid.split(f"/{spec.name}/", 1)[1])


def tags_dict(view: dict[str, Any], spec: TypeSpec) -> dict[str, str]:
    if not spec.tag_property:
        return {}
    return tag_map(view.get("properties", {}).get(spec.tag_property))


def tags_value(tags: dict[str, str], spec: TypeSpec) -> Any:
    """``tags`` as the value of ``spec``'s tag property, in its ``tag_format``."""
    return tags_in_format(tags, spec.ownership.get("tag_format"))


PHASE_NAMES = {pb.PHASE_RESOLVE: "resolve", pb.PHASE_OBSERVE: "observe", pb.PHASE_SECRETS: "secrets",
               pb.PHASE_APPLY: "apply"}


class _Cloud:
    """Per-thread daemon client that drops ``None`` parameters (optional on the
    wire) and forwards who is calling (``auth``: the phase and the credentials
    the engine handed for it, step 12)."""

    def __init__(self, client: FakeCloudClient, auth: dict[str, Any] | None = None):
        self._client = client
        self._auth = auth

    def cloud(self, op: str, /, **params: Any) -> Any:
        out = {k: v for k, v in params.items() if v is not None}
        if self._auth is not None:
            out["auth"] = self._auth
        return self._client.cloud(op, **out)


# --------------------------------------------------------------------------- extension


class Extension(pb_grpc.ExtensionServicer):
    def __init__(self, socket_path: str, registry: FakeRegistry, index: dict[str, str]):
        self._socket = socket_path
        self._registry = registry
        self._index = index
        self._local = threading.local()
        self._credentials: dict[tuple[str, int], Any] = {}
        self._lock = threading.Lock()

    # -- plumbing ----------------------------------------------------------------

    def _instance(self, backend: pb.BackendConfig) -> dict[str, Any]:
        """The backend instance handed to the cloud operations (hook: a
        provider adds the config keys its operations need, e.g. the AWS
        provider's per-type API choice)."""
        return instance_of(backend)

    def _cloud(self, request: Any = None) -> _Cloud:
        """The daemon client of this thread, acting with the credentials of
        ``request``'s (backend, phase) when given (10: one identity per phase)."""
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._local.client = FakeCloudClient(self._socket, timeout=None)
        if request is None:
            return _Cloud(client)
        with self._lock:
            credentials = self._credentials.get((request.backend.backend_id, request.phase))
        return _Cloud(client, {"phase": PHASE_NAMES.get(request.phase), "credentials": credentials})

    def _gate(self, context: grpc.ServicerContext, backend: pb.BackendConfig | None = None) -> None:
        """Plain-provider mode: every Extension RPC is UNIMPLEMENTED."""
        instance = self._instance(backend) if backend is not None and backend.config.json else None
        config = self._cloud().cloud("config", **({"instance": instance} if instance else {}))
        if not config["extension"]:
            context.abort(grpc.StatusCode.UNIMPLEMENTED, "buldoz.v1.Extension is switched off (plain mode)")

    def _spec(self, type_name: str, context: grpc.ServicerContext) -> TypeSpec:
        try:
            return self._registry.get(type_name)
        except KeyError:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"unknown type {type_name!r}")
            raise  # unreachable

    def _sensitive(self, spec: TypeSpec, properties: dict[str, Any]) -> list[pb.AttributePath]:
        return [path_of(p) for p in sorted(properties) if spec.meta(p).get("sensitive")]

    def _observation(self, spec: TypeSpec, view: dict[str, Any], via: int) -> pb.Observation:
        props = view.get("properties", {})
        obs = pb.Observation(
            pid=view["pid"],
            identifier=jv(view["identifier"]),
            type=spec.name,
            properties=pb.MarkedValue(value=jv(props), sensitive_paths=self._sensitive(spec, props)),
            tags=tags_dict(view, spec),
            etag=view.get("etag", ""),
            via=via,
        )
        obs.observed_at.CopyFrom(ts(time.time()))
        if view.get("created_at"):
            obs.created_at.CopyFrom(ts(view["created_at"]))
        return obs

    def _done(self, spec: TypeSpec, view: dict[str, Any], generated: dict[str, Any] | None = None):
        props = dict(view.get("properties", {}))
        props.update(generated or {})
        return pb.OperationResult(done=pb.OperationResult.Done(
            pid=view["pid"],
            identifier=jv(view["identifier"]),
            properties=pb.MarkedValue(value=jv(props), sensitive_paths=self._sensitive(spec, props)),
            etag=view.get("etag", ""),
        ))

    def _result(self, spec: TypeSpec, result: dict[str, Any]) -> pb.OperationResult:
        if "pending" in result:
            pending = result["pending"]
            return pb.OperationResult(pending=pb.OperationResult.Pending(
                lro_token=pending["token"], identifier=jv(pending.get("identifier")),
                retry_after=duration_pb2.Duration(nanos=100_000_000),
            ))
        done = result["done"]
        if "properties" not in done:  # delete: {pid, deleted}
            return pb.OperationResult(done=pb.OperationResult.Done(pid=done.get("pid", "")))
        return self._done(spec, done, done.get("generated"))

    # -- describe / identity ---------------------------------------------------------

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
            concurrency=pb.Concurrency(max_inflight=32,
                                       rates_per_second={"fake:mutate": 50.0, "fake:read": 200.0},
                                       op_family={name: families for name in self._index}),
        )

    def UpdateCredentials(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        with self._lock:
            self._credentials[(request.backend.backend_id, request.phase)] = from_jv(request.credentials)
        return pb.UpdateCredentialsResponse()

    def WhoAmI(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        with self._lock:
            credentials = self._credentials.get((request.backend.backend_id, request.phase))
        if credentials is None:  # ambient: the identity the backend config names
            instance = self._instance(request.backend)
            credentials = {"account": instance.get("account"), "partition": instance.get("partition", "fake")}
        try:
            who = self._cloud(request).cloud("whoami", credentials=credentials)
        except CloudError as exc:
            return pb.WhoAmIResponse(error=error_pb(exc))
        return pb.WhoAmIResponse(principal=who["principal"], identity=who["identity"],
                                 ownership_codec=self._codec(self._instance(request.backend)))

    def _codec(self, instance: dict[str, Any] | None) -> pb.OwnershipCodec:
        """Codec of the daemon profile of this backend instance (default profile without one)."""
        config = self._cloud().cloud("config", **({"instance": instance} if instance else {}))
        prefix, charset, value_max, case_sensitive = CODECS[config["profile"]]
        return pb.OwnershipCodec(
            keys=pb.OwnershipCodec.Keys(managed_by=prefix + "managed-by", stack=prefix + "stack",
                                        address=prefix + "address"),
            value_charset=charset, value_max=value_max, case_sensitive=case_sensitive,
        )

    # -- observe ---------------------------------------------------------------------

    def ObserveBatch(self, request, context) -> Iterator[pb.ObserveBatchResponse]:  # noqa: N802
        self._gate(context, request.backend)
        instance = self._instance(request.backend)
        for req in request.requests:
            spec = self._spec(req.type, context)
            rid = req.request_id
            try:
                yield from self._observe_one(rid, spec, instance, req, self._cloud(request))
            except CloudError as exc:
                yield pb.ObserveBatchResponse(request_id=rid, partial=pb.ObserveBatchResponse.Partial(
                    error=error_pb(exc)))
            yield pb.ObserveBatchResponse(request_id=rid, done=pb.ObserveBatchResponse.Done())

    def _observe_one(self, rid: int, spec: TypeSpec, instance: dict[str, Any], req, cloud: _Cloud) -> Iterator:
        which = req.WhichOneof("selector")
        via = pb.Observation.BULK

        def emit(views: list[dict[str, Any]]) -> Iterator:
            for view in views:
                yield pb.ObserveBatchResponse(request_id=rid, observation=self._observation(spec, view, via))

        if which in ("by_ids", "by_natural_key"):
            values = [from_jv(v) for v in (req.by_ids.identifiers if which == "by_ids" else req.by_natural_key.keys)]
            if spec.bulk and which in spec.selectors:
                found = cloud.cloud("list", instance=instance, type=spec.name, selector={which: values})
                yield from emit(found["items"])
                for missing in found.get("absent", []):
                    yield pb.ObserveBatchResponse(request_id=rid, absent=pb.ObserveBatchResponse.Absent(
                        identifier=jv(missing)))
                return
            # No list API (or natural key == primary identifier): one read per value.
            via = pb.Observation.READ
            for value in values:
                identifier = value if which == "by_ids" else {k: value[k] for k in spec.primary}
                try:
                    yield from emit([cloud.cloud("read", instance=instance, type=spec.name, identifier=identifier)])
                except CloudError as exc:
                    if exc.error_class != "NotFound":
                        raise
                    yield pb.ObserveBatchResponse(request_id=rid, absent=pb.ObserveBatchResponse.Absent(
                        identifier=jv(identifier)))
            return
        if which == "by_owner":
            prefix = CODECS[cloud.cloud("config", instance=instance)["profile"]][0]
            selector = {"by_owner": {"tags": {prefix + "managed-by": req.by_owner.encoded_store_id,
                                              prefix + "stack": req.by_owner.encoded_stack}}}
        elif which == "children_of":
            parent_type = req.children_of.parent_pid.split("/")[4]
            parent_spec = self._registry.get(parent_type)
            parent_id = self.identifier_from_pid(parent_spec, req.children_of.parent_pid)
            selector = {"children_of": {"parent_id": next(iter(parent_id.values())), "parent_type": parent_type}}
        elif which == "unowned_since":
            selector = {"unowned_since": {"since": req.unowned_since.since.ToNanoseconds() / 1e9,
                                          "marker_prefixes": ["buldoz:", "buldoz-"]}}
        else:  # inventory (06): unowned objects matching the filter
            selector = {"inventory": from_jv(req.inventory.filter) or {}}
        found = cloud.cloud("list", instance=instance, type=spec.name, selector=selector)
        yield from emit(found["items"])

    def OwnedTypes(self, request, context):  # noqa: N802
        """05 § owned_types (proposal): the daemon's tag index, one call for every type."""
        self._gate(context, request.backend)
        instance = self._instance(request.backend)
        cloud = self._cloud(request)
        try:
            prefix = CODECS[cloud.cloud("config", instance=instance)["profile"]][0]
            out = cloud.cloud("owned_types", instance=instance,
                              tags={prefix + "managed-by": request.encoded_store_id,
                                    prefix + "stack": request.encoded_stack})
        except CloudError as exc:
            return pb.OwnedTypesResponse(error=error_pb(exc))
        return pb.OwnedTypesResponse(types=out["types"], complete_for=out["complete_for"])

    # -- identify / import -------------------------------------------------------------

    def identifier_from_pid(self, spec: TypeSpec, pid: str) -> dict[str, Any]:
        """Parse a pid of this provider's format (overridden by providers reusing this class)."""
        return identifier_from_pid(spec, pid)

    def Identify(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        spec = self._spec(request.type, context)
        instance = self._instance(request.backend)
        desired = from_jv(request.desired) or {}
        if request.mode == pb.IdentifyRequest.PLAN:
            if spec.assigned != "derived" or not all(k in desired for k in spec.primary):
                return pb.IdentifyResponse(unknown_until_create=pb.IdentifyResponse.UnknownUntilCreate())
            identifier = {k: desired[k] for k in spec.primary}
            return pb.IdentifyResponse(found=pb.IdentifyResponse.Found(
                pid=pid_for(spec, instance, identifier), identifier=jv(identifier)))
        try:
            candidates = self._recover_candidates(spec, instance, request, desired, self._cloud(request))
        except CloudError as exc:
            return pb.IdentifyResponse(error=error_pb(exc))
        excluded = set(request.exclude_pids)
        found = [pb.IdentifyResponse.Found(pid=v["pid"], identifier=jv(v["identifier"]))
                 for pid, v in sorted(candidates.items()) if pid not in excluded]
        if not found:
            return pb.IdentifyResponse(not_found=pb.IdentifyResponse.NotFound())
        if len(found) > 1:
            return pb.IdentifyResponse(ambiguous=pb.IdentifyResponse.Ambiguous(candidates=found))
        return pb.IdentifyResponse(found=found[0])

    def _recover_candidates(self, spec, instance, request, desired, cloud: _Cloud) -> dict[str, dict[str, Any]]:
        """Recover mode (05 § identify): try every clue the intent journaled; the
        union of what they find is the candidate set."""
        out: dict[str, dict[str, Any]] = {}

        def read(identifier: dict[str, Any]) -> None:
            try:
                view = cloud.cloud("read", instance=instance, type=spec.name, identifier=identifier)
                out[view["pid"]] = view
            except CloudError as exc:
                if exc.error_class != "NotFound":
                    raise

        if request.pid_expected:
            read(self.identifier_from_pid(spec, request.pid_expected))
        hint = from_jv(request.identifier_hint)
        if hint:
            read(hint)
        if request.ownership_tags and spec.tag_property and "by_owner" in spec.selectors and spec.bulk:
            found = cloud.cloud("list", instance=instance, type=spec.name,
                                selector={"by_owner": {"tags": dict(request.ownership_tags)}})
            out.update({v["pid"]: v for v in found["items"]})
        if spec.natural_key and all(k in desired for k in spec.natural_key):
            key = {k: desired[k] for k in spec.natural_key}
            if spec.bulk and "by_natural_key" in spec.selectors:
                found = cloud.cloud("list", instance=instance, type=spec.name, selector={"by_natural_key": [key]})
                out.update({v["pid"]: v for v in found["items"]})
            elif set(spec.natural_key) == set(spec.primary):
                read(key)
        # client_token: like EC2's `client-token` filter, objects created with an
        # idempotency token can be found by it (client-token types only).
        if request.client_token and spec.idempotency == "client_token":
            found = cloud.cloud("find_by_token", instance=instance, type=spec.name, client_token=request.client_token)
            out.update({v["pid"]: v for v in found["items"]})
        return out

    def Import(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        spec = self._spec(request.type, context)
        try:
            view = self._cloud(request).cloud("read", instance=self._instance(request.backend), type=spec.name,
                                              identifier=from_jv(request.identifier))
        except CloudError as exc:
            return pb.ImportResponse(error=error_pb(exc))
        return pb.ImportResponse(observation=self._observation(spec, view, pb.Observation.READ))

    # -- apply / poll ----------------------------------------------------------------------

    def Apply(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        spec = self._spec(request.type, context)
        try:
            return self._apply(spec, self._instance(request.backend), request, self._cloud(request))
        except CloudError as exc:
            return pb.OperationResult(error=error_pb(exc))

    def _writable(self, spec: TypeSpec, desired: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in desired.items() if k not in spec.read_only and k != spec.tag_property}

    def _apply(self, spec: TypeSpec, instance: dict[str, Any], request, cloud: _Cloud) -> pb.OperationResult:
        desired = from_jv(request.desired) or {}
        identifier = from_jv(request.identifier)
        ownership = dict(request.ownership_tags) if spec.tag_property else {}
        wanted_tags = {**tag_map(desired.get(spec.tag_property or "")), **ownership}
        step = request.step or None

        if request.op == pb.ApplyRequest.CREATE:
            props = self._writable(spec, desired)
            if spec.steps:  # composite: the create step only takes what it covers
                covers = {str(p[0]) for s in spec.steps if s["name"] == "create" for p in s.get("covers", [])}
                props = {k: v for k, v in props.items() if k in covers}
            if spec.tag_property and spec.tag_on_create:
                props[spec.tag_property] = tags_value(wanted_tags, spec)
            result = cloud.cloud("create", instance=instance, type=spec.name, properties=props,
                                 client_token=request.client_token or None)
            if "pending" in result or not spec.tag_property or spec.tag_on_create or not wanted_tags:
                return self._result(spec, result)
            # No tag on create (05 § apply): create, then tag in the same Apply.
            generated = result["done"].get("generated")
            ident = result["done"]["identifier"]
            if spec.steps:
                tagged = cloud.cloud("update", instance=instance, type=spec.name, identifier=ident,
                                     properties={spec.tag_property: tags_value(wanted_tags, spec)}, step="tags")
            else:
                tagged = cloud.cloud("tag", instance=instance, type=spec.name, identifier=ident,
                                     tags=tags_list(wanted_tags))
            return self._done(spec, tagged["done"], generated)

        if request.op == pb.ApplyRequest.DELETE:
            return self._result(spec, cloud.cloud("delete", instance=instance, type=spec.name,
                                                  identifier=identifier, step=step if step == "empty" else None))

        if request.op != pb.ApplyRequest.UPDATE:
            raise CloudError({"class": "Invalid", "code": "BadOp", "message": f"op {request.op}"})
        etag = request.prior.etag or None
        applied = from_jv(request.prior.applied) or {}
        if spec.steps:  # composite: exactly one step per call
            covers = {str(p[0]) for s in spec.steps if s["name"] == step for p in s.get("covers", [])}
            props = {k: desired.get(k) for k in covers if k in desired or k in applied}
            if spec.tag_property in covers:
                props[spec.tag_property] = tags_value(wanted_tags, spec)
            return self._result(spec, cloud.cloud("update", instance=instance, type=spec.name, identifier=identifier,
                                                  properties=props, step=step, etag=etag))
        props = self._writable(spec, desired)
        for key in self._writable(spec, applied):
            props.setdefault(key, None)  # removed from config → back to default (03 § three-way diff)
        if spec.tag_api == "inline" and spec.tag_property:
            props[spec.tag_property] = tags_value(self._merged_tags(cloud, spec, instance, identifier, applied,
                                                                    wanted_tags), spec)
        result = cloud.cloud("update", instance=instance, type=spec.name, identifier=identifier,
                             properties=props, etag=etag) if props else {"done": cloud.cloud(
                                 "read", instance=instance, type=spec.name, identifier=identifier)}
        if spec.tag_property and spec.tag_api == "separate" and "done" in result:
            result = self._sync_tags(cloud, spec, instance, identifier, applied, wanted_tags) or result
        return self._result(spec, result)

    def _merged_tags(self, cloud: _Cloud, spec, instance, identifier, applied, wanted) -> dict[str, str]:
        """Foreign tags survive: only keys we applied before and no longer want go away (03)."""
        current = tags_dict(cloud.cloud("read", instance=instance, type=spec.name, identifier=identifier), spec)
        dropped = set(tag_map(applied.get(spec.tag_property))) - set(wanted)
        return {**{k: v for k, v in current.items() if k not in dropped}, **wanted}

    def _sync_tags(self, cloud: _Cloud, spec, instance, identifier, applied, wanted) -> dict[str, Any] | None:
        current = tags_dict(cloud.cloud("read", instance=instance, type=spec.name, identifier=identifier), spec)
        dropped = sorted((set(tag_map(applied.get(spec.tag_property))) - set(wanted)) & set(current))
        changed = {k: v for k, v in wanted.items() if current.get(k) != v}
        result = None
        if dropped:
            result = cloud.cloud("untag", instance=instance, type=spec.name, identifier=identifier, keys=dropped)
        if changed:
            result = cloud.cloud("tag", instance=instance, type=spec.name, identifier=identifier,
                                 tags=tags_list(changed))
        return result

    def Poll(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        spec = self._spec(request.type, context)
        try:
            return self._result(spec, self._cloud(request).cloud("poll", token=request.lro_token))
        except CloudError as exc:
            return pb.OperationResult(error=error_pb(exc))

    # -- events / secrets ----------------------------------------------------------------

    def Events(self, request, context):  # noqa: N802
        """05 § events: the daemon's out-of-band change feed, cursor-based."""
        self._gate(context, request.backend)
        try:
            out = self._cloud(request).cloud("events", instance=self._instance(request.backend), cursor=request.cursor,
                                             types=list(request.types))
        except CloudError as exc:
            return pb.EventsResponse(error=error_pb(exc))
        kinds = {"changed": pb.Event.CHANGED, "deleted": pb.Event.DELETED}
        events, cursor = out["events"], out["cursor"]
        if request.max_events and len(events) > request.max_events:
            # cursors are change sequence numbers: resume after the last event returned
            events = events[: request.max_events]
            cursor = str(events[-1]["seq"])
        return pb.EventsResponse(cursor=cursor, cursor_expired=out["cursor_expired"],
                                 events=[pb.Event(pid=e["pid"], kind=kinds[e["kind"]], at=ts(e["at"])) for e in events])

    def PutSecret(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        tags = {**dict(request.ownership_tags), "buldoz:pid": request.pid,
                "buldoz:generation": str(request.generation)}
        try:
            out = self._cloud(request).cloud("put_secret", uri=request.uri, value=request.value.decode("utf-8"),
                                             tags=tags)
        except CloudError as exc:
            return pb.PutSecretResponse(error=error_pb(exc))
        return pb.PutSecretResponse(version=str(out["version"]))

    def SecretMeta(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        try:
            out = self._cloud(request).cloud("secret_meta", uri=request.uri)
        except CloudError as exc:
            return pb.SecretMetaResponse(error=error_pb(exc))
        if not out.get("exists"):
            return pb.SecretMetaResponse(exists=False)
        tags = out.get("tags") or {}
        return pb.SecretMetaResponse(exists=True, pid=tags.get("buldoz:pid", ""),
                                     generation=int(tags.get("buldoz:generation") or 0),
                                     version=str(out.get("version", "")))


    def GetSecret(self, request, context):  # noqa: N802
        """10 § Phases (`secrets`), step 12: the value of a secret ref this provider serves."""
        self._gate(context, request.backend)
        try:
            out = self._cloud(request).cloud("get_secret", uri=request.uri)
        except CloudError as exc:
            return pb.GetSecretResponse(error=error_pb(exc))
        return pb.GetSecretResponse(value=str(out["value"]).encode("utf-8"), version=str(out.get("version", "")))

    def WrapKey(self, request, context):  # noqa: N802
        """15 § Keys (step 14): fake KMS encrypt bound to the encryption context."""
        self._gate(context, request.backend)
        try:
            out = self._cloud(request).cloud("kms_wrap", key_uri=request.key_uri,
                                             plaintext=base64.b64encode(request.plaintext).decode(),
                                             context=dict(request.context))
        except CloudError as exc:
            return pb.WrapKeyResponse(error=error_pb(exc))
        return pb.WrapKeyResponse(wrapped=base64.b64decode(out["wrapped"]))

    def UnwrapKey(self, request, context):  # noqa: N802
        self._gate(context, request.backend)
        try:
            out = self._cloud(request).cloud("kms_unwrap", key_uri=request.key_uri,
                                             wrapped=base64.b64encode(request.wrapped).decode(),
                                             context=dict(request.context))
        except CloudError as exc:
            return pb.UnwrapKeyResponse(error=error_pb(exc))
        return pb.UnwrapKeyResponse(plaintext=base64.b64decode(out["plaintext"]))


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
