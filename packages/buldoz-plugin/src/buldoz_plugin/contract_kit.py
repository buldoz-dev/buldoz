"""Contract kit: what every provider serving ``buldoz.v1.Extension`` must
satisfy (CF-02, docs/specs/m0/07-conformance.md § G; operations in 05).

The kit talks to the provider only over gRPC. Everything provider-specific
(backend config, sample resources, how to inject a failure) comes from a
``Driver``: the fake provider's driver injects faults through the fake
cloud daemon; an AWS driver (M2) will use real API conditions instead.

Usage: ``for check in CHECKS: check(Kit(channel, driver))``; each check
raises ``ContractViolation`` with a precise message on failure.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .gen.buldoz.v1 import extension_pb2 as pb
from .gen.buldoz.v1 import extension_pb2_grpc as pb_grpc

__all__ = ["CHECKS", "ContractViolation", "Driver", "Kit", "Sample"]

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


class Driver(Protocol):
    backend_id: str
    config: dict[str, Any]
    store_id: str  # encoded value of the managed-by marker

    def samples(self) -> dict[str, Sample]:
        """Roles: ``tagged`` (provider-assigned id, tag on create), ``late_tag``
        (no tag on create), ``derived`` (identity derived from desired),
        ``lro`` (long-running create/delete), ``secret`` (generated attribute)."""
        ...

    def expected_identity(self) -> dict[str, str]: ...
    def injectable_classes(self) -> list[str]: ...
    def inject(self, op: str, type_name: str, error_class: str) -> None: ...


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
        pb.ObserveRequest(request_id=1, type=sample.type, by_ids=pb.ByIds(identifiers=[done.identifier, missing])),
        pb.ObserveRequest(request_id=2, type=sample.type,
                          by_owner=pb.ByOwner(encoded_store_id=kit.driver.store_id, encoded_stack=stack)),
    )
    by_ids = _kinds(results[1], "observation")
    require([o.pid for o in by_ids] == [done.pid], f"by_ids: observations {[o.pid for o in by_ids]}")
    require(len(_kinds(results[1], "absent")) == 1, "by_ids: the missing identifier must come back as Absent")
    owned = _kinds(results[2], "observation")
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
    r = kit.identify(sample.type, recover, ownership_tags=tags)
    require(r.WhichOneof("result") == "found" and r.found.pid == first.pid, f"recover by tags: {r}")
    r = kit.identify(sample.type, recover, ownership_tags=tags, exclude_pids=[first.pid])
    require(r.WhichOneof("result") == "not_found", f"recover must honour exclude_pids: {r}")
    r = kit.identify(sample.type, recover, pid_expected=first.pid)
    require(r.WhichOneof("result") == "found" and r.found.pid == first.pid, f"recover by pid_expected: {r}")
    r = kit.identify(sample.type, recover, identifier_hint=first.identifier)
    require(r.WhichOneof("result") == "found" and r.found.pid == first.pid, f"recover by identifier hint: {r}")
    second = kit.settle(sample.type, kit.apply(pb.ApplyRequest.CREATE, sample.type, desired=sample.desired("b"),
                                               tags=tags, token=uuid.uuid4().hex))
    r = kit.identify(sample.type, recover, ownership_tags=tags)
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
