"""Contract kit: what every provider serving ``buldoz.v1.Extension`` must
satisfy (CF-02, docs/specs/m0/07-conformance.md § G; operations in 05).

The kit talks to the provider only over gRPC. Everything provider-specific
(backend config, sample resources, how to inject a failure) comes from a
``Driver``: the fake provider's driver injects faults through the fake
cloud daemon; an AWS driver (M2) will use real API conditions instead.

Usage: ``for check in CHECKS: check(Kit(channel, driver))``; each check
raises ``ContractViolation`` with a precise message on failure.

Eventual consistency: a provider whose lists lag a write (AWS: SQS
``ListQueues`` right after ``CreateQueue``, M4 night of 12-16) declares how
long in its driver's ``lag_s``; the checks that search for an object just
created (by owner tags, ``ListResource``) then ask again for that long before
concluding. Reads by identifier are never waited for.

Plain mode (05 § Operation mapping, fallback column): ``PLAIN_CHECKS`` with
``PlainKit`` exercise the tfplugin6 surface every Terraform provider serves,
as a plain Terraform tool would use it. The driver then also implements
``PlainDriver``. ``PlainKit(..., encoding="msgpack")`` sends cty msgpack
values like Terraform does (real cty unknowns in plans); the default
``"json"`` uses plain JSON values (unknowns listed in ``planned_private``).
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import cty
from .gen.buldoz.v1 import extension_pb2 as pb
from .gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from .gen.tfplugin6 import tfplugin6_pb2 as tf
from .gen.tfplugin6 import tfplugin6_pb2_grpc as tf_grpc

__all__ = ["CHECKS", "PLAIN_CHECKS", "ContractViolation", "Driver", "Kit", "PlainDriver", "PlainKit", "Sample"]

HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
TAXONOMY = {
    "Transient": "TRANSIENT", "Throttled": "THROTTLED", "AlreadyExists": "ALREADY_EXISTS",
    "PreconditionFailed": "PRECONDITION_FAILED", "DependencyViolation": "DEPENDENCY_VIOLATION",
    "OperationInProgress": "OPERATION_IN_PROGRESS", "NotFound": "NOT_FOUND", "Invalid": "INVALID",
    "Forbidden": "FORBIDDEN", "QuotaExceeded": "QUOTA_EXCEEDED", "Fatal": "FATAL",
}


class ContractViolation(AssertionError):
    pass


def require(condition: Any, message: str) -> None:
    if not condition:
        raise ContractViolation(message)


@dataclass
class Sample:
    """A resource the driver knows how to create on its provider."""

    type: str
    desired: Callable[[str], dict[str, Any]]  # unique suffix → desired properties
    update: dict[str, Any] = field(default_factory=dict)  # properties an UPDATE changes
    generated: str | None = None  # attribute the provider generates (sensitive), if any
    replace: dict[str, Any] = field(default_factory=dict)  # a create-only change (plain: requires_replace)
    write_only: str | None = None  # a write-only attribute set by ``desired``, if any


class Driver(Protocol):
    backend_id: str
    config: dict[str, Any]
    store_id: str  # encoded value of the managed-by marker
    # optional ``lag_s: float``: how long the provider's lists may miss an object
    # just created or retagged (default 0: lists are current)

    def samples(self) -> dict[str, Sample]:
        """Roles: ``tagged`` (provider-assigned id, tag on create), ``late_tag``
        (no tag on create), ``derived`` (identity derived from desired),
        ``lro`` (long-running create/delete), ``secret`` (generated attribute)."""
        ...

    def expected_identity(self) -> dict[str, str]: ...
    def injectable_classes(self) -> list[str]: ...
    def inject(self, op: str, type_name: str, error_class: str) -> str | None:
        """Make the next ``op`` on ``type_name`` fail with ``error_class``;
        returns the provider error code to expect, when the driver knows it."""
        ...


class PlainDriver(Driver, Protocol):
    """What the plain-mode kit additionally needs from a driver."""

    def provider_config(self) -> dict[str, Any]: ...
    def tf_type(self, type_name: str) -> str:
        """Registry type → Terraform resource type name."""
        ...

    def tags_config(self, type_name: str, tags: dict[str, str]) -> dict[str, Any]:
        """Configuration fragment setting these tags on that type."""
        ...

    def identity_data_source(self) -> str:
        """The curated identity data source (05 § Operation mapping: whoami fallback)."""
        ...


class Kit:
    def __init__(self, channel: Any, driver: Driver):
        self.stub = pb_grpc.ExtensionStub(channel)
        self.driver = driver
        self.backend = pb.BackendConfig(backend_id=driver.backend_id, config=_jv(driver.config))
        self._codec: pb.OwnershipCodec | None = None

    # -- helpers -----------------------------------------------------------------

    @property
    def codec(self) -> pb.OwnershipCodec:
        if self._codec is None:
            self._codec = self.stub.Describe(pb.DescribeRequest()).ownership_codec
        return self._codec

    def markers(self, stack: str, address: str) -> dict[str, str]:
        keys = self.codec.keys
        return {keys.managed_by: self.driver.store_id, keys.stack: stack, keys.address: address}

    def sample(self, role: str) -> Sample:
        sample = self.driver.samples().get(role)
        require(sample is not None, f"driver provides no {role!r} sample")
        return sample

    def create(self, role: str, stack: str, address: str, token: str | None = None) -> tuple[Sample, Any]:
        sample = self.sample(role)
        self.last_desired = sample.desired(uuid.uuid4().hex[:8])
        result = self.apply(pb.ApplyRequest.CREATE, sample.type, desired=self.last_desired,
                            tags=self.markers(stack, address), token=token or uuid.uuid4().hex)
        return sample, self.settle(sample.type, result)

    def apply(self, op: int, type_name: str, *, desired: dict | None = None, identifier: Any = None,
              tags: dict | None = None, token: str = "", step: str = "", prior: pb.Prior | None = None):
        request = pb.ApplyRequest(phase=pb.PHASE_APPLY, backend=self.backend, op=op, type=type_name,
                                  desired=_jv(desired or {}), ownership_tags=tags or {}, client_token=token,
                                  step=step)
        if identifier is not None:
            request.identifier.CopyFrom(identifier)
        if prior is not None:
            request.prior.CopyFrom(prior)
        return self.stub.Apply(request)

    def settle(self, type_name: str, result: pb.OperationResult, max_polls: int = 50) -> pb.OperationResult.Done:
        """Follow Pending results with Poll until Done (05 § poll)."""
        for _ in range(max_polls):
            kind = result.WhichOneof("result")
            if kind == "done":
                return result.done
            require(kind == "pending", f"unexpected result {kind}: {result}")
            require(result.pending.lro_token, "Pending without lro_token")
            result = self.stub.Poll(pb.PollRequest(phase=pb.PHASE_APPLY, backend=self.backend, type=type_name,
                                                   lro_token=result.pending.lro_token))
        raise ContractViolation(f"operation on {type_name} still pending after {max_polls} polls")

    def observe(self, *requests: pb.ObserveRequest) -> dict[int, list[pb.ObserveBatchResponse]]:
        out: dict[int, list[pb.ObserveBatchResponse]] = {r.request_id: [] for r in requests}
        for response in self.stub.ObserveBatch(pb.ObserveBatchRequest(
                phase=pb.PHASE_OBSERVE, backend=self.backend, requests=list(requests))):
            require(response.request_id in out, f"response for unknown request {response.request_id}")
            require(not out[response.request_id] or out[response.request_id][-1].WhichOneof("result") != "done",
                    f"request {response.request_id}: results after Done")
            out[response.request_id].append(response)
        for rid, responses in out.items():
            kinds = [r.WhichOneof("result") for r in responses]
            require(kinds and kinds[-1] == "done" and kinds.count("done") == 1,
                    f"request {rid} must end with exactly one Done, got {kinds}")
        return out

    def identify(self, type_name: str, mode: int, **fields: Any) -> pb.IdentifyResponse:
        return self.stub.Identify(pb.IdentifyRequest(phase=pb.PHASE_OBSERVE, backend=self.backend, type=type_name,
                                                     mode=mode, **fields))


def _lag(driver: Any) -> float:
    return float(getattr(driver, "lag_s", 0.0) or 0.0)


def eventually(ask: Callable[[], Any], good: Callable[[Any], bool], lag_s: float) -> Any:
    """``ask()`` until ``good(answer)`` or ``lag_s`` seconds have passed; the last
    answer (the check then requires on it). ``lag_s`` 0: asked once."""
    deadline = time.monotonic() + lag_s
    pause = 0.25
    while True:
        answer = ask()
        if good(answer) or time.monotonic() >= deadline:
            return answer
        time.sleep(min(pause, max(0.0, deadline - time.monotonic())))
        pause = min(pause * 2, 4.0)


def _jv(value: Any) -> pb.JsonValue:
    return pb.JsonValue(json=json.dumps(value).encode("utf-8"))


def _from_jv(value: pb.JsonValue) -> Any:
    return json.loads(value.json) if value.json else None


def _kinds(responses: list[pb.ObserveBatchResponse], kind: str) -> list[Any]:
    return [getattr(r, kind) for r in responses if r.WhichOneof("result") == kind]


# --------------------------------------------------------------------------- checks


def check_describe(kit: Kit) -> None:
    d = kit.stub.Describe(pb.DescribeRequest())
    require(d.kind, "describe: empty kind")
    require(d.contract >= 1, "describe: contract major must be >= 1")
    require(d.identity_config, "describe: identity_config is empty")
    require(d.types, "describe: no types")
    for name, info in d.types.items():
        require(":" in name, f"describe: type {name!r} is not namespaced")
        require(HASH.match(info.registry_entry_hash), f"describe: {name} registry hash {info.registry_entry_hash!r}")
    keys = d.ownership_codec.keys
    require(keys.managed_by and keys.stack and keys.address, "describe: ownership codec keys missing")
    require(len({keys.managed_by, keys.stack, keys.address}) == 3, "describe: codec keys must differ")
    require(d.ownership_codec.value_max > 0, "describe: codec value_max must be > 0")
    require(isinstance(_from_jv(d.config_schema), dict), "describe: config_schema is not a JSON object")
    require(d.concurrency.max_inflight > 0, "describe: concurrency.max_inflight must be > 0")
    for name in d.concurrency.op_family:
        require(name in d.types, f"describe: op_family names unknown type {name}")


def check_whoami(kit: Kit) -> None:
    who = kit.stub.WhoAmI(pb.WhoAmIRequest(phase=pb.PHASE_OBSERVE, backend=kit.backend))
    require(not who.HasField("error"), f"whoami: {who.error}")
    require(who.principal, "whoami: empty principal")
    for key, value in kit.driver.expected_identity().items():
        require(who.identity.get(key) == value, f"whoami: identity[{key}] = {who.identity.get(key)!r}, want {value!r}")


def check_create_and_observe(kit: Kit) -> None:
    stack = "kit-" + uuid.uuid4().hex[:6]
    sample, done = kit.create("tagged", stack, "net-a")
    require(done.pid and done.identifier.json, "create: Done needs pid and identifier")
    missing = _jv({k: "kit-missing-" + uuid.uuid4().hex[:6] for k in _from_jv(done.identifier)})
    results = kit.observe(
        pb.ObserveRequest(request_id=1, type=sample.type, by_ids=pb.ByIds(identifiers=[done.identifier, missing])))
    by_ids = _kinds(results[1], "observation")
    require([o.pid for o in by_ids] == [done.pid], f"by_ids: observations {[o.pid for o in by_ids]}")
    require(len(_kinds(results[1], "absent")) == 1, "by_ids: the missing identifier must come back as Absent")
    owner = pb.ObserveRequest(request_id=2, type=sample.type,
                              by_owner=pb.ByOwner(encoded_store_id=kit.driver.store_id, encoded_stack=stack))
    owned = eventually(lambda: _kinds(kit.observe(owner)[2], "observation"),
                       lambda found: [o.pid for o in found] == [done.pid], _lag(kit.driver))
    require([o.pid for o in owned] == [done.pid], f"by_owner: {[o.pid for o in owned]}, want only {done.pid}")
    markers = kit.markers(stack, "net-a")
    require(all(owned[0].tags.get(k) == v for k, v in markers.items()),
            f"by_owner: ownership markers missing from tags {dict(owned[0].tags)}")


def check_tag_after_create(kit: Kit) -> None:
    """Types without tag on create get their markers within the same Apply (05 § apply)."""
    stack = "kit-" + uuid.uuid4().hex[:6]
    sample, done = kit.create("late_tag", stack, "late-a")
    [obs] = _kinds(kit.observe(pb.ObserveRequest(request_id=1, type=sample.type,
                                                 by_ids=pb.ByIds(identifiers=[done.identifier])))[1], "observation")
    markers = kit.markers(stack, "late-a")
    require(all(obs.tags.get(k) == v for k, v in markers.items()), f"late tag: markers missing {dict(obs.tags)}")


def check_identify_plan(kit: Kit) -> None:
    tagged = kit.sample("tagged")
    r = kit.identify(tagged.type, pb.IdentifyRequest.PLAN, desired=_jv(tagged.desired("x")))
    require(r.WhichOneof("result") == "unknown_until_create",
            f"identify plan: provider-assigned identity must be unknown_until_create, got {r.WhichOneof('result')}")
    derived = kit.sample("derived")
    desired = derived.desired(uuid.uuid4().hex[:8])
    r = kit.identify(derived.type, pb.IdentifyRequest.PLAN, desired=_jv(desired))
    require(r.WhichOneof("result") == "found", f"identify plan: derived identity must be found, got {r}")
    done = kit.settle(derived.type, kit.apply(pb.ApplyRequest.CREATE, derived.type, desired=desired,
                                              tags=kit.markers("kit-plan", "derived"), token=uuid.uuid4().hex))
    require(done.pid == r.found.pid, f"identify plan: predicted pid {r.found.pid} != created {done.pid}")


def check_identify_recover(kit: Kit) -> None:
    stack = "kit-" + uuid.uuid4().hex[:6]
    sample, first = kit.create("tagged", stack, "rec-a")
    tags = kit.markers(stack, "rec-a")
    recover = pb.IdentifyRequest.RECOVER
    r = eventually(lambda: kit.identify(sample.type, recover, ownership_tags=tags),
                   lambda r: r.WhichOneof("result") != "not_found", _lag(kit.driver))
    require(r.WhichOneof("result") == "found" and r.found.pid == first.pid, f"recover by tags: {r}")
    r = kit.identify(sample.type, recover, ownership_tags=tags, exclude_pids=[first.pid])
    require(r.WhichOneof("result") == "not_found", f"recover must honour exclude_pids: {r}")
    r = kit.identify(sample.type, recover, pid_expected=first.pid)
    require(r.WhichOneof("result") == "found" and r.found.pid == first.pid, f"recover by pid_expected: {r}")
    r = kit.identify(sample.type, recover, identifier_hint=first.identifier)
    require(r.WhichOneof("result") == "found" and r.found.pid == first.pid, f"recover by identifier hint: {r}")
    second = kit.settle(sample.type, kit.apply(pb.ApplyRequest.CREATE, sample.type, desired=sample.desired("b"),
                                               tags=tags, token=uuid.uuid4().hex))
    r = eventually(lambda: kit.identify(sample.type, recover, ownership_tags=tags),
                   lambda r: r.WhichOneof("result") == "ambiguous", _lag(kit.driver))
    require(r.WhichOneof("result") == "ambiguous", f"two objects with one address must be Ambiguous: {r}")
    require({c.pid for c in r.ambiguous.candidates} == {first.pid, second.pid}, f"ambiguous candidates: {r}")


def check_lro(kit: Kit) -> None:
    sample = kit.sample("lro")
    result = kit.apply(pb.ApplyRequest.CREATE, sample.type, desired=sample.desired(uuid.uuid4().hex[:8]),
                       tags=kit.markers("kit-lro", "slow"), token=uuid.uuid4().hex)
    require(result.WhichOneof("result") == "pending", f"lro create must be Pending, got {result.WhichOneof('result')}")
    require(result.pending.identifier.json, "Pending must carry the identifier as soon as known (03 § write protocol)")
    done = kit.settle(sample.type, result)
    gone = kit.settle(sample.type, kit.apply(pb.ApplyRequest.DELETE, sample.type, identifier=done.identifier))
    require(gone.pid == done.pid, f"lro delete Done pid {gone.pid} != {done.pid}")
    results = kit.observe(pb.ObserveRequest(request_id=1, type=sample.type,
                                            by_ids=pb.ByIds(identifiers=[done.identifier])))
    require(len(_kinds(results[1], "absent")) == 1, "deleted object must be Absent")


def check_import(kit: Kit) -> None:
    sample, done = kit.create("tagged", "kit-import", "imp")
    r = kit.stub.Import(pb.ImportRequest(phase=pb.PHASE_APPLY, backend=kit.backend, type=sample.type,
                                         identifier=done.identifier))
    require(not r.HasField("error"), f"import: {r.error}")
    require(r.observation.pid == done.pid, f"import: pid {r.observation.pid} != {done.pid}")
    require(r.observation.via == pb.Observation.READ, "import: observation via must be READ")


def check_sensitive_marks(kit: Kit) -> None:
    sample, done = kit.create("secret", "kit-secret", "sec")
    require(sample.generated, "secret sample must name its generated attribute")
    props = _from_jv(done.properties.value) or {}
    require(sample.generated in props, f"create Done must return the generated {sample.generated}")
    marked = {tuple(s.attribute_name for s in p.steps) for p in done.properties.sensitive_paths}
    require((sample.generated,) in marked, f"generated {sample.generated} must be marked sensitive, marks {marked}")
    [obs] = _kinds(kit.observe(pb.ObserveRequest(request_id=1, type=sample.type,
                                                 by_ids=pb.ByIds(identifiers=[done.identifier])))[1], "observation")
    require(sample.generated not in (_from_jv(obs.properties.value) or {}),
            "a generated secret must not be readable after create")


def check_update_and_delete(kit: Kit) -> None:
    sample, done = kit.create("tagged", "kit-upd", "upd")
    require(sample.update, "tagged sample must define an update")
    desired = {**kit.last_desired, **sample.update}  # same identity, only the update changes
    updated = kit.settle(sample.type, kit.apply(pb.ApplyRequest.UPDATE, sample.type, desired=desired,
                                                identifier=done.identifier, tags=kit.markers("kit-upd", "upd"),
                                                prior=pb.Prior(applied=done.properties.value, etag=done.etag)))
    props = _from_jv(updated.properties.value) or {}
    for key, value in sample.update.items():
        require(props.get(key) == value, f"update: {key} = {props.get(key)!r}, want {value!r}")
    kit.settle(sample.type, kit.apply(pb.ApplyRequest.DELETE, sample.type, identifier=done.identifier))
    results = kit.observe(pb.ObserveRequest(request_id=1, type=sample.type,
                                            by_ids=pb.ByIds(identifiers=[done.identifier])))
    require(len(_kinds(results[1], "absent")) == 1, "deleted object must be Absent")


def check_error_classes(kit: Kit) -> None:
    """Each failure the driver can inject comes back with its taxonomy class (05 § error taxonomy)."""
    sample = kit.sample("tagged")
    for name in kit.driver.injectable_classes():
        kit.driver.inject("create", sample.type, name)
        result = kit.apply(pb.ApplyRequest.CREATE, sample.type, desired=sample.desired("err"),
                           tags=kit.markers("kit-err", "err"), token=uuid.uuid4().hex)
        require(result.WhichOneof("result") == "error", f"{name}: injected failure not reported ({result})")
        got = pb.Error.Class.Name(getattr(result.error, "class"))
        require(got == TAXONOMY[name], f"{name}: provider reported {got}, want {TAXONOMY[name]}")
        require(result.error.raw.code, f"{name}: raw provider code missing")


CHECKS: list[Callable[[Kit], None]] = [
    check_describe,
    check_whoami,
    check_create_and_observe,
    check_tag_after_create,
    check_identify_plan,
    check_identify_recover,
    check_lro,
    check_import,
    check_sensitive_marks,
    check_update_and_delete,
    check_error_classes,
]


# =========================================================================== plain mode


def _set(value: tf.DynamicValue) -> bool:
    return bool(value.json or value.msgpack)


def _errors(diagnostics: Any) -> list[Any]:
    return [d for d in diagnostics if d.severity == tf.Diagnostic.ERROR]


def _no_errors(diagnostics: Any, what: str) -> None:
    errors = _errors(diagnostics)
    require(not errors, f"{what}: " + "; ".join(f"{d.summary} ({d.detail})" for d in errors))


class PlainKit:
    """Drives the tfplugin6 surface like a plain Terraform tool, in JSON or
    msgpack ``DynamicValue``s."""

    def __init__(self, channel: Any, driver: PlainDriver, encoding: str = "json"):
        if encoding not in ("json", "msgpack"):
            raise ValueError(f"encoding must be json or msgpack, not {encoding!r}")
        self.stub = tf_grpc.ProviderStub(channel)
        self.driver = driver
        self.encoding = encoding
        self._schema: Any = None
        self._identity_schemas: Any = None

    # -- values ------------------------------------------------------------------

    def type_of(self, kind: str, name: str = "") -> cty.Type:
        """Wire type of a schema: provider, resource, identity, list or data."""
        schema = self.schema
        if kind == "provider":
            return cty.block_type(schema.provider.block)
        if kind == "resource":
            return cty.block_type(schema.resource_schemas[name].block)
        if kind == "list":
            return cty.block_type(schema.list_resource_schemas[name].block)
        if kind == "data":
            return cty.block_type(schema.data_source_schemas[name].block)
        if kind == "identity":
            if self._identity_schemas is None:
                self._identity_schemas = self.stub.GetResourceIdentitySchemas(
                    tf.GetResourceIdentitySchemas.Request()).identity_schemas
            return cty.object_type({a.name: cty.parse_type(a.type)
                                    for a in self._identity_schemas[name].identity_attributes})
        raise ValueError(f"unknown schema kind {kind!r}")

    def dv(self, value: Any, kind: str, name: str = "") -> tf.DynamicValue:
        if self.encoding == "msgpack":
            return tf.DynamicValue(msgpack=cty.encode_msgpack(value, self.type_of(kind, name)))
        return tf.DynamicValue(json=json.dumps(value).encode("utf-8"))

    def value(self, dynamic_value: tf.DynamicValue, kind: str, name: str = "") -> Any:
        if dynamic_value.msgpack:
            return cty.decode_msgpack(dynamic_value.msgpack, self.type_of(kind, name))
        return json.loads(dynamic_value.json) if dynamic_value.json else None

    def unknown_names(self, plan: Any, tf_type: str) -> set[str]:
        """Attributes a plan left unknown: cty unknowns, or JSON's planned_private list."""
        if plan.planned_state.msgpack:
            planned = self.value(plan.planned_state, "resource", tf_type) or {}
            return {n for n, v in planned.items() if cty.is_unknown(v)}
        paths = json.loads(plan.planned_private or b"{}").get("unknown_paths", [])
        return {p[0] for p in paths if len(p) == 1}

    @property
    def schema(self) -> Any:
        if self._schema is None:
            self._schema = self.stub.GetProviderSchema(tf.GetProviderSchema.Request())
        return self._schema

    def attributes(self, tf_type: str) -> dict[str, Any]:
        require(tf_type in self.schema.resource_schemas, f"no schema for {tf_type}")
        return {a.name: a for a in self.schema.resource_schemas[tf_type].block.attributes}

    def sample(self, role: str) -> Sample:
        sample = self.driver.samples().get(role)
        require(sample is not None, f"driver provides no {role!r} sample")
        return sample

    def configure(self) -> None:
        _no_errors(self.stub.ConfigureProvider(tf.ConfigureProvider.Request(
            terraform_version="buldoz-kit", config=self.dv(self.driver.provider_config(), "provider"))).diagnostics,
            "configure")

    def config(self, tf_type: str, values: dict[str, Any]) -> dict[str, Any]:
        """A full configuration object: Terraform sends every attribute, null when unset."""
        return {name: values.get(name) for name in self.attributes(tf_type)}

    def proposed(self, tf_type: str, prior: dict[str, Any] | None, config: dict[str, Any]) -> dict[str, Any]:
        """Terraform core's proposed new state: config values, prior values for
        computed attributes the config leaves null."""
        out = {}
        for name, attr in self.attributes(tf_type).items():
            value = config.get(name)
            if value is None and attr.computed and prior:
                value = prior.get(name)
            out[name] = value
        return out

    def plan(self, tf_type: str, prior: dict | None, config: dict | None) -> Any:
        proposed = None if config is None else self.proposed(tf_type, prior, config)
        dv = self.dv
        response = self.stub.PlanResourceChange(tf.PlanResourceChange.Request(
            type_name=tf_type, prior_state=dv(prior, "resource", tf_type),
            proposed_new_state=dv(proposed, "resource", tf_type), config=dv(config, "resource", tf_type)))
        _no_errors(response.diagnostics, f"plan {tf_type}")
        return response

    def apply(self, tf_type: str, prior: dict | None, plan: Any, config: dict | None) -> Any:
        return self.stub.ApplyResourceChange(tf.ApplyResourceChange.Request(
            type_name=tf_type, prior_state=self.dv(prior, "resource", tf_type), planned_state=plan.planned_state,
            config=self.dv(config, "resource", tf_type), planned_private=plan.planned_private))

    def create(self, role: str, stack: str, address: str) -> tuple[Sample, str, dict, dict]:
        """Plan + apply a create; returns (sample, tf_type, config, new_state)."""
        sample = self.sample(role)
        tf_type = self.driver.tf_type(sample.type)
        markers = {"buldoz:managed-by": self.driver.store_id, "buldoz:stack": stack, "buldoz:address": address}
        config = self.config(tf_type, {**sample.desired(uuid.uuid4().hex[:8]),
                                       **self.driver.tags_config(sample.type, markers)})
        _no_errors(self.stub.ValidateResourceConfig(tf.ValidateResourceConfig.Request(
            type_name=tf_type, config=self.dv(config, "resource", tf_type))).diagnostics, f"validate {tf_type}")
        plan = self.plan(tf_type, None, config)
        applied = self.apply(tf_type, None, plan, config)
        _no_errors(applied.diagnostics, f"apply create {tf_type}")
        state = self.value(applied.new_state, "resource", tf_type)
        require(isinstance(state, dict), f"apply create {tf_type}: no new state")
        return sample, tf_type, config, state

    def read(self, tf_type: str, state: dict) -> Any:
        response = self.stub.ReadResource(tf.ReadResource.Request(
            type_name=tf_type, current_state=self.dv(state, "resource", tf_type)))
        _no_errors(response.diagnostics, f"read {tf_type}")
        return self.value(response.new_state, "resource", tf_type)

    def delete(self, tf_type: str, state: dict) -> None:
        plan = self.plan(tf_type, state, None)
        require(self.value(plan.planned_state, "resource", tf_type) is None,
                f"plan destroy {tf_type}: planned state must be null")
        applied = self.apply(tf_type, state, plan, None)
        _no_errors(applied.diagnostics, f"apply delete {tf_type}")
        require(self.value(applied.new_state, "resource", tf_type) is None,
                f"apply delete {tf_type}: new state must be null")


def _identity_of(kit: PlainKit, response_identity: Any, tf_type: str) -> Any:
    data = response_identity.identity_data
    return kit.value(data, "identity", tf_type) if _set(data) else None


def plain_check_schema(kit: PlainKit) -> None:
    metadata = kit.stub.GetMetadata(tf.GetMetadata.Request())
    _no_errors(metadata.diagnostics, "metadata")
    schema = kit.schema
    resources = [r.type_name for r in metadata.resources]
    require(resources, "metadata: no resources")
    for name in resources:
        require(name in schema.resource_schemas, f"metadata lists {name} without a schema")
    identities = kit.stub.GetResourceIdentitySchemas(tf.GetResourceIdentitySchemas.Request()).identity_schemas
    for name in resources:
        require(name in identities and identities[name].identity_attributes, f"{name}: no identity schema")
    for listed in metadata.list_resources:
        require(listed.type_name in schema.list_resource_schemas, f"list resource {listed.type_name} has no schema")
    data_sources = [d.type_name for d in metadata.data_sources]
    require(kit.driver.identity_data_source() in data_sources, "the curated identity data source is not served")


def plain_check_configure(kit: PlainKit) -> None:
    good = kit.driver.provider_config()
    _no_errors(kit.stub.ValidateProviderConfig(tf.ValidateProviderConfig.Request(
        config=kit.dv(good, "provider"))).diagnostics, "validate provider config")
    if kit.encoding == "msgpack":  # an undeclared attribute cannot even be encoded: send nulls instead
        bad_config = kit.dv(dict.fromkeys(kit.type_of("provider").attrs), "provider")
    else:
        bad_config = kit.dv({"nonsense": 1}, "provider")
    bad = kit.stub.ValidateProviderConfig(tf.ValidateProviderConfig.Request(config=bad_config))
    require(_errors(bad.diagnostics), "an invalid provider config must be refused")
    kit.configure()


def plain_check_lifecycle(kit: PlainKit) -> None:
    """create → read → no-op plan → update → replace plan → import → list → delete."""
    kit.configure()
    stack = "plain-" + uuid.uuid4().hex[:6]
    sample, tf_type, config, state = kit.create("tagged", stack, "life")
    attributes = kit.attributes(tf_type)
    identity_keys = [a.name for a in kit.stub.GetResourceIdentitySchemas(
        tf.GetResourceIdentitySchemas.Request()).identity_schemas[tf_type].identity_attributes]
    require(all(state.get(k) is not None for k in identity_keys), f"create: identity {identity_keys} not in state")
    read = kit.read(tf_type, state)
    require(read == state, f"read after create differs: {read} != {state}")

    noop = kit.plan(tf_type, state, config)
    require(kit.value(noop.planned_state, "resource", tf_type) == state, "no-op plan must equal the prior state")
    require(not noop.requires_replace, "no-op plan must not require replace")

    require(sample.update, "tagged sample must define an update")
    updated_config = kit.config(tf_type, {**config, **sample.update})
    plan = kit.plan(tf_type, state, updated_config)
    require(not plan.requires_replace, f"update plan must not replace: {plan.requires_replace}")
    applied = kit.apply(tf_type, state, plan, updated_config)
    _no_errors(applied.diagnostics, "apply update")
    state = kit.value(applied.new_state, "resource", tf_type)
    for key, value in sample.update.items():
        require(state.get(key) == value, f"update: {key} = {state.get(key)!r}, want {value!r}")
    planned = kit.value(plan.planned_state, "resource", tf_type)
    unknown = kit.unknown_names(plan, tf_type)
    for name, value in planned.items():  # apply honours the plan except where it planned unknowns
        if name not in unknown and name in attributes and not attributes[name].write_only:
            require(state.get(name) == value, f"apply changed {name}: planned {value!r}, got {state.get(name)!r}")

    if sample.replace:
        replace_plan = kit.plan(tf_type, state, kit.config(tf_type, {**updated_config, **sample.replace}))
        paths = {p.steps[0].attribute_name for p in replace_plan.requires_replace}
        require(set(sample.replace) <= paths, f"create-only change must require replace: {paths}")

    identity = {k: state[k] for k in identity_keys}
    imported = kit.stub.ImportResourceState(tf.ImportResourceState.Request(
        type_name=tf_type, identity=tf.ResourceIdentityData(identity_data=kit.dv(identity, "identity", tf_type))))
    _no_errors(imported.diagnostics, "import")
    require(len(imported.imported_resources) == 1, "import must return one resource")
    imported_state = kit.value(imported.imported_resources[0].state, "resource", tf_type)
    for name, value in state.items():
        if not attributes[name].sensitive:
            require(imported_state.get(name) == value, f"import: {name} = {imported_state.get(name)!r}, want {value!r}")

    if tf_type in kit.schema.list_resource_schemas:
        def listed() -> list[Any]:
            events = list(kit.stub.ListResource(tf.ListResource.Request(
                type_name=tf_type, config=kit.dv({"tags": {"buldoz:stack": stack}}, "list", tf_type),
                include_resource_object=True)))
            for event in events:
                _no_errors(event.diagnostic, "list")
            return [_identity_of(kit, e.identity, tf_type) for e in events]

        found = eventually(listed, lambda found: found == [identity], _lag(kit.driver))
        require(found == [identity], f"list by owner tag: {found}, want [{identity}]")

    kit.delete(tf_type, state)
    require(kit.read(tf_type, state) is None, "read after delete must return a null state")


def plain_check_unknowns(kit: PlainKit) -> None:
    """A create plan leaves computed-only attributes unknown: real cty unknowns in
    msgpack; in JSON (no unknown) null in planned_state and listed in planned_private."""
    kit.configure()
    sample = kit.sample("tagged")
    tf_type = kit.driver.tf_type(sample.type)
    config = kit.config(tf_type, sample.desired("unk"))
    plan = kit.plan(tf_type, None, config)
    unknown = kit.unknown_names(plan, tf_type)
    planned = kit.value(plan.planned_state, "resource", tf_type)
    computed_only = [n for n, a in kit.attributes(tf_type).items() if a.computed and not a.optional]
    for name in computed_only:
        shown = cty.is_unknown(planned.get(name)) if kit.encoding == "msgpack" else planned.get(name) is None
        require(name in unknown and shown, f"create plan: {name} must be unknown")


def plain_check_tag_after_create(kit: PlainKit) -> None:
    kit.configure()
    _, tf_type, _, state = kit.create("late_tag", "plain-late", "late")
    require(kit.read(tf_type, state) == state, "late-tag type: read differs from the applied state")
    tags_attr = next(iter(kit.driver.tags_config(kit.sample("late_tag").type, {"k": "v"})))
    require(state.get(tags_attr), "tags must be set by the same ApplyResourceChange")
    kit.delete(tf_type, state)


def plain_check_composite(kit: PlainKit) -> None:
    """Every step of a composite runs within one ApplyResourceChange."""
    if "composite" not in kit.driver.samples():
        return
    kit.configure()
    sample, tf_type, config, state = kit.create("composite", "plain-comp", "comp")
    for name, value in config.items():
        if value is not None and not kit.attributes(tf_type)[name].write_only:
            require(state.get(name) == value, f"composite create: {name} = {state.get(name)!r}, want {value!r}")
    kit.delete(tf_type, state)


def plain_check_lro(kit: PlainKit) -> None:
    """Long-running operations complete within one blocking ApplyResourceChange."""
    kit.configure()
    _, tf_type, _, state = kit.create("lro", "plain-lro", "slow")
    require(kit.read(tf_type, state) is not None, "LRO create must have completed when apply returns")
    kit.delete(tf_type, state)
    require(kit.read(tf_type, state) is None, "LRO delete must have completed when apply returns")


def plain_check_secrets(kit: PlainKit) -> None:
    kit.configure()
    sample, tf_type, _, state = kit.create("secret", "plain-sec", "sec")
    attributes = kit.attributes(tf_type)
    if sample.generated:
        require(attributes[sample.generated].sensitive, f"{sample.generated} must be sensitive in the schema")
        require(state.get(sample.generated), "the generated secret must be in the state returned by create")
        require(kit.read(tf_type, state).get(sample.generated) == state[sample.generated],
                "read must keep the generated secret it cannot fetch again")
    if sample.write_only:
        require(attributes[sample.write_only].write_only, f"{sample.write_only} must be write_only")
        require(state.get(sample.write_only) is None, "write-only values are never in state")
    kit.delete(tf_type, state)


def plain_check_fault_diagnostics(kit: PlainKit) -> None:
    """Failures are error diagnostics whose summary carries the provider code (05 § Errors in fallback)."""
    kit.configure()
    sample = kit.sample("tagged")
    tf_type = kit.driver.tf_type(sample.type)
    for name in kit.driver.injectable_classes():
        code = kit.driver.inject("create", sample.type, name)
        config = kit.config(tf_type, sample.desired("fault"))
        plan = kit.plan(tf_type, None, config)
        applied = kit.apply(tf_type, None, plan, config)
        errors = _errors(applied.diagnostics)
        require(errors, f"{name}: injected failure not reported as an error diagnostic")
        require(errors[0].summary, f"{name}: empty diagnostic summary")
        if code:
            require(code in errors[0].summary, f"{name}: code {code!r} not in summary {errors[0].summary!r}")
        require(kit.value(applied.new_state, "resource", tf_type) is None,
                f"{name}: a failed create must leave no state")


def plain_check_identity_data_source(kit: PlainKit) -> None:
    kit.configure()
    source = kit.driver.identity_data_source()
    config = kit.dv(dict.fromkeys(kit.type_of("data", source).attrs), "data", source)
    response = kit.stub.ReadDataSource(tf.ReadDataSource.Request(type_name=source, config=config))
    _no_errors(response.diagnostics, "identity data source")
    state = kit.value(response.state, "data", source) or {}
    for key, value in kit.driver.expected_identity().items():
        require(state.get(key) == value, f"identity data source: {key} = {state.get(key)!r}, want {value!r}")


PLAIN_CHECKS: list[Callable[[PlainKit], None]] = [
    plain_check_schema,
    plain_check_configure,
    plain_check_lifecycle,
    plain_check_unknowns,
    plain_check_tag_after_create,
    plain_check_composite,
    plain_check_lro,
    plain_check_secrets,
    plain_check_fault_diagnostics,
    plain_check_identity_data_source,
]
