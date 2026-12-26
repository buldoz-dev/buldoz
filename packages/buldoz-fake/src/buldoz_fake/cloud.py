"""In-memory fake cloud (docs/plan/step4-wire-protocol.md).

Owns every fake object, across backend instances ``(partition, account,
region)``. Behaviour comes from the fake registry entries (registry.py); the
control API (07 § Fake backend) injects faults, lag, throttling, LRO lengths,
tag profiles and the extension flag, and exposes the call log.

All methods are called under one lock by the daemon; errors are
``FakeError`` carrying a 05 taxonomy class.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import ipaddress
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from buldoz_core.jcs import canonical_str
from buldoz_provider.permissions import allows, selector_covers
from buldoz_provider.tags import tag_map, tags_in_format

from . import permissions as perm
from .cel_lite import evaluate
from .registry import FakeRegistry, TypeSpec

ERROR_CLASSES = (
    "Transient", "Throttled", "AlreadyExists", "PreconditionFailed", "DependencyViolation",
    "OperationInProgress", "NotFound", "Invalid", "Forbidden", "QuotaExceeded", "Fatal",
)
MUTATING = {"create", "update", "delete", "tag", "untag", "put_secret"}
READING = {"read", "list", "poll", "owned_types"}
LISTINGS = {"by_owner", "children_of", "unowned_since", "inventory"}  # list selectors control.list_pages pages
DEFAULT_LRO_POLLS = 2


class FakeError(Exception):
    def __init__(self, error_class: str, code: str, message: str, retry_after: float | None = None):
        assert error_class in ERROR_CLASSES, error_class
        super().__init__(message)
        self.error_class, self.code, self.message, self.retry_after = error_class, code, message, retry_after

    def to_wire(self) -> dict[str, Any]:
        out = {"class": self.error_class, "code": self.code, "message": self.message}
        if self.retry_after is not None:
            out["retry_after"] = self.retry_after
        return out


# Tag rules of the ownership-codec profiles (03 § Ownership codec per backend).
PROFILES: dict[str, dict[str, Any]] = {
    "aws": {"max_tags": 50, "key_max": 128, "value_max": 256,
            "key_re": re.compile(r"^[\w .:/=+\-@]+$"), "value_re": re.compile(r"^[\w .:/=+\-@]*$")},
    "azure": {"max_tags": 50, "key_max": 512, "value_max": 256,
              "key_re": re.compile(r"^[^<>%&\\?/]+$"), "value_re": re.compile(r"^.*$", re.S)},
    "gcp": {"max_tags": 64, "key_max": 63, "value_max": 63,
            "key_re": re.compile(r"^[a-z][a-z0-9_-]*$"), "value_re": re.compile(r"^[a-z0-9_-]*$")},
}

Instance = tuple[str, str, str]  # (partition, account, region)


def _omit(value: Any, key: str, default: str) -> Any:
    """``value`` without any nested ``key`` whose value is ``default`` (respell ``omit:``)."""
    if isinstance(value, dict):
        return {k: _omit(v, key, default) for k, v in value.items() if not (k == key and v == default)}
    if isinstance(value, list):
        return [_omit(v, key, default) for v in value]
    return value


def _instance(raw: dict[str, Any]) -> Instance:
    try:
        return (str(raw.get("partition", "fake")), str(raw["account"]), str(raw["region"]))
    except (KeyError, TypeError):
        raise FakeError("Invalid", "BadInstance", "instance needs account and region") from None


@dataclass
class Obj:
    type: str
    instance: Instance  # region is "-" for global types
    identifier: dict[str, Any]
    props: dict[str, Any]  # everything readable, incl. tags under the tag property
    write_only: dict[str, Any] = field(default_factory=dict)
    client_token: str | None = None
    version: int = 1
    generation: int = 0
    created_at: float = 0.0
    status: str = "available"  # available | creating | updating | deleting (LRO in flight)
    lag_left: int = 0
    lag_view: dict[str, Any] | None = None  # what lagging reads still return (None = not yet visible)
    list_lag_left: int = 0  # list calls that still miss the object (control.list_lag)

    @property
    def pid(self) -> str:
        partition, account, region = self.instance
        return make_pid(partition, account, region, self.type, self.identifier)


def make_pid(partition: str, account: str, region: str, type_name: str, identifier: dict[str, Any]) -> str:
    """The fake's pids follow the plain-provider format the engine builds
    (05 § Operation mapping): ``fake/<partition>/<account>/<region|->/<type>/<JCS
    of the identifier>``, so a backend keeps its pids whether the extension is
    on or off (step 17)."""
    return f"fake/{partition}/{account}/{region}/{type_name}/{canonical_str(dict(identifier))}"


@dataclass
class Operation:
    token: str
    op: str  # create | update | delete
    obj: Obj
    polls_left: int
    result: dict[str, Any] | None = None
    # control.lose_operation: every poll answers this error (the provider lost the request)
    lost: dict[str, Any] | None = None
    anonymous: bool = False  # its Pending answers carry no identifier


class FakeCloud:
    def __init__(self, registry: FakeRegistry, clock=time.time):
        self.registry = registry
        self.clock = clock
        self.lock = threading.RLock()
        self.reset()

    # ================================================================ state

    def reset(self) -> dict[str, Any]:
        self.objects: dict[str, Obj] = {}  # pid -> object
        self.ghosts: dict[str, Obj] = {}  # deleted objects still visible to lagging reads
        self.operations: dict[str, Operation] = {}
        self.secrets: dict[str, dict[str, Any]] = {}
        self.counter = 0
        self.calls_log: list[dict[str, Any]] = []
        self.fail_rules: list[dict[str, Any]] = []
        self.lose_rules: list[dict[str, Any]] = []
        self.crash_rules: list[dict[str, Any]] = []
        self.lag_reads: dict[str, int] = {}
        self.lag_results: set[str] = set()  # types whose mutation results lag too (control.lag results)
        self.list_lags: dict[str, int] = {}  # type -> list calls a created/retagged object is missing from
        self.list_lag_lookups: set[str] = set()  # types whose by_natural_key lookups lag too
        self.throttles: dict[str, dict[str, float]] = {}
        self.lro_polls: dict[str, int] = {}
        self.lro_ops: dict[str, set[str]] = {}  # type -> ops answering Pending (control.lro ops), else the registry's
        self.lost_operations: list[dict[str, Any]] = []  # control.lose_operation rules
        self.profiles: dict[Instance, str] = {}
        # BULDOZ_FAKE_EXTENSION=off: start (and reset) as a plain Terraform
        # provider, for the engine suites' extension-off run (step 17).
        self.extension: bool = os.environ.get("BULDOZ_FAKE_EXTENSION", "on") != "off"
        self.extension_by_instance: dict[Instance, bool] = {}
        self.stable_computed: set[str] = set()  # types whose provider-computed values ignore writes
        # types whose natural-key create of an existing, identical object answers
        # it instead of AlreadyExists (control.returns_existing: SQS CreateQueue)
        self.returns_existing: set[str] = set()
        # (type, property) -> spelling the provider returns (control.respell, RG-07)
        self.respellings: dict[tuple[str, str], str] = {}
        # replicas without a property: update results, then reads (control.missing)
        self.missing_rules: list[dict[str, Any]] = []
        # Change feed (05 § events): out-of-band changes only, like a CloudTrail
        # filter excluding the engine's principal. Cursor = last seq seen;
        # cursors below `changes_floor` have lost their history.
        self.changes: list[dict[str, Any]] = []
        self.changes_floor = 0
        # Credentials (10, step 12): principals refused, sessions expiring.
        self.denied: set[str] = set()
        self.expiring: dict[str, int] = {}  # session -> calls it may still make
        self.expired: set[str] = set()
        self.current_auth: dict[str, Any] | None = None
        # Fake KMS (15 § Keys, step 14): key URI -> 256-bit key; principal ->
        # stacks whose encryption context it may use (absent: any stack).
        self.kms_keys: dict[str, bytes] = {}
        self.kms_restrictions: dict[str, set[str]] = {}
        # Tag index (05 § owned_types, proposal): served unless switched off;
        # `owned_incomplete` are types the index does not cover (an AWS
        # resource type the Tagging API does not list).
        self.owned_types_on: bool = os.environ.get("BULDOZ_FAKE_OWNED_TYPES", "on") != "off"
        self.owned_incomplete: set[str] = set()
        # op -> seconds every call of that op takes, outside the cloud lock
        # (control.latency): concurrent callers overlap, the daemon counts them.
        # `latency_left`: op -> calls still slowed (`times`; absent: every call)
        self.latency: dict[str, float] = {}
        self.latency_left: dict[str, int] = {}
        # 05 § observe, silence timeout: the provider's capability (control.observe_progress);
        # listings answered in pages (control.list_pages): type (None: every type) -> pages
        self.observe_progress: bool = True
        self.list_pages: dict[str | None, int] = {}
        # Permissions (18, M7.2): principal -> the statements its calls are
        # authorized against (control.enforce_permissions; absent: allow all);
        # the provider's capability (control.permissions) and an answer it
        # adds to every query of one phase (◆ the phase-violation test);
        # forced check decisions (control.check_answer).
        self.enforced: dict[str, list[dict[str, Any]]] = {}
        self.permissions_mode = "on"
        self.permissions_inject: dict[str, Any] | None = None
        self.check_answers: list[dict[str, Any]] = []
        # (type, property) -> {seconds, error}: a create of `type` naming in
        # `property` an object made less than `seconds` ago fails (control.propagation)
        self.propagations: dict[tuple[str, str], dict[str, Any]] = {}
        # Provider functions (20, FN3; control.functions): names whose results
        # the provider makes depend on call order (the kit's impure_function
        # control), and refs whose Describe hash it replaces (FN-11).
        self.impure_functions: list[str] = []
        self.function_hashes: dict[str, str] = {}
        return {}

    def _spec(self, type_name: str) -> TypeSpec:
        try:
            return self.registry.get(type_name)
        except KeyError:
            raise FakeError("Invalid", "UnknownType", f"unknown type {type_name!r}") from None

    def _scope(self, spec: TypeSpec, inst: Instance) -> Instance:
        return (inst[0], inst[1], "-") if spec.global_location else inst

    def _find(self, spec: TypeSpec, inst: Instance, identifier: dict[str, Any]) -> Obj:
        scope = self._scope(spec, inst)
        for obj in self.objects.values():
            if obj.type == spec.name and obj.instance == scope and obj.identifier == _ident(spec, identifier):
                return obj
        raise FakeError("NotFound", f"{spec.short}.NotFound", f"{spec.name} {identifier} not found")

    # ================================================================ views

    def _view(self, obj: Obj) -> dict[str, Any]:
        """What a read returns: never write-only nor generated secrets."""
        spec = self._spec(obj.type)
        hidden = spec.write_only | spec.generated_secrets
        return {
            "pid": obj.pid,
            "type": obj.type,
            "identifier": dict(obj.identifier),
            "properties": {k: self._spelled(obj.type, k, copy.deepcopy(v)) for k, v in obj.props.items()
                           if k not in hidden},
            "etag": f'"{obj.version}"',
            "created_at": obj.created_at,
            "status": obj.status,
        }

    def _spelled(self, type_name: str, prop: str, value: Any) -> Any:
        """An equivalent value spelled the provider's way (control.respell):
        what real APIs do with case, CIDR host bits, set order or DNS dots."""
        how = self.respellings.get((type_name, prop))
        if how is None or value is None:
            return value
        if how == "upper" and isinstance(value, str):
            return value.upper()
        if how == "lower" and isinstance(value, str):
            return value.lower()
        if how == "cidr" and isinstance(value, str):
            try:
                return str(ipaddress.ip_network(value, strict=False))
            except ValueError:
                return value
        if how == "reverse" and isinstance(value, list):
            return list(reversed(value))
        if how == "trailing_dot" and isinstance(value, str):
            return value if value.endswith(".") else value + "."
        if how == "json_spaced" and isinstance(value, str):
            try:
                return json.dumps(json.loads(value), indent=1, sort_keys=False)
            except ValueError:
                return value
        if how.startswith("omit:"):
            key, _, default = how[len("omit:"):].partition("=")
            return _omit(value, key, default)
        return value

    def _visible(self, obj: Obj) -> dict[str, Any] | None:
        """Read through eventual consistency (control.lag)."""
        if obj.lag_left > 0:
            obj.lag_left -= 1
            return copy.deepcopy(obj.lag_view)
        return self._view(obj)

    def _start_lag(self, obj: Obj, previous: dict[str, Any] | None) -> None:
        reads = self.lag_reads.get(obj.type, 0)
        if reads:
            obj.lag_left, obj.lag_view = reads, previous

    def _start_list_lag(self, obj: Obj) -> None:
        """A created or retagged object is missing from the next lists (control.list_lag)."""
        lists = self.list_lags.get(obj.type, 0)
        if lists:
            obj.list_lag_left = lists

    def _listed(self, obj: Obj) -> bool:
        """Whether a search (a list by anything but identifiers, ``find_by_token``)
        sees the object yet (control.list_lag); a miss counts down."""
        if obj.list_lag_left > 0:
            obj.list_lag_left -= 1
            return False
        return True

    def _missing(self, obj: Obj, view: dict[str, Any] | None, *, step: str | None = None,
                 result: bool = False) -> dict[str, Any] | None:
        """``view`` as a replica without a property answers it (control.missing):
        an update's result (of the rule's step, if any) while the rule has
        results left; then, once those are spent, that object's reads."""
        if view is None:
            return None
        for rule in self.missing_rules:
            if rule["type"] != obj.type:
                continue
            if result and rule["results"] > 0 and rule["step"] in (None, step):
                rule["results"] -= 1
                rule["pid"] = obj.pid
            elif not result and rule["results"] == 0 and rule["reads"] > 0 and rule.get("pid") == obj.pid:
                rule["reads"] -= 1
            else:
                continue
            view = {**view, "properties": {k: v for k, v in (view.get("properties") or {}).items()
                                           if k != rule["property"]}}
        return view

    def _written(self, obj: Obj) -> dict[str, Any]:
        """A mutation's result: the new state, or, with ``lag(results=True)``,
        what a lagging read returns (the provider read it back from a stale replica)."""
        if obj.type in self.lag_results and obj.lag_left > 0:
            return self._visible(obj)
        return self._view(obj)

    # ================================================================ checks

    def _validate(self, spec: TypeSpec, props: dict[str, Any]) -> None:
        errors = sorted(spec.validator.iter_errors(props), key=lambda e: list(e.absolute_path))
        if errors:
            err = errors[0]
            where = "/".join(str(p) for p in err.absolute_path) or "/"
            raise FakeError("Invalid", "ValidationError", f"{spec.name} at {where}: {err.message}")

    def _check_tags(self, inst: Instance, tags: Any) -> None:
        """``tags``: a tag property value in either format (list_kv or map)."""
        if not tags:
            return
        profile = PROFILES[self.profiles.get(inst, "aws")]
        if len(tags) > profile["max_tags"]:
            raise FakeError("Invalid", "TooManyTags", f"{len(tags)} tags > {profile['max_tags']}")
        for key, value in tag_map(tags).items():
            key, value = str(key), str(value)
            if not key or len(key) > profile["key_max"] or not profile["key_re"].match(key):
                raise FakeError("Invalid", "InvalidTagKey", f"tag key {key!r} not allowed by this profile")
            if len(value) > profile["value_max"] or not profile["value_re"].match(value):
                raise FakeError("Invalid", "InvalidTagValue", f"tag value {value!r} not allowed by this profile")

    def _check_parent(self, spec: TypeSpec, inst: Instance, props: dict[str, Any]) -> None:
        for parent_type, prop, _mode in self.registry.collections.get(spec.name, []):
            parent_spec = self._spec(parent_type)
            parent_id = props.get(prop)
            key = parent_spec.primary[0]
            if not any(
                o.type == parent_type and o.instance == self._scope(parent_spec, inst) and o.identifier.get(key) == parent_id
                and o.status != "deleting"
                for o in self.objects.values()
            ):
                raise FakeError("Invalid", "ParentNotFound", f"{prop}={parent_id!r}: no {parent_type} with that id")

    def _check_propagated(self, spec: TypeSpec, props: dict[str, Any]) -> None:
        """control.propagation: the object a property names (by an identifier
        value or its Arn) is too new to be used — an IAM role a Lambda function
        or a CodeBuild project cannot assume yet (real AWS, 12-15 and 12-19)."""
        now = self.clock()
        for (type_name, prop), rule in self.propagations.items():
            value = props.get(prop)
            if type_name != spec.name or value is None:
                continue
            for obj in self.objects.values():
                if (value in obj.identifier.values() or obj.props.get("Arn") == value) \
                        and now - obj.created_at < rule["seconds"]:
                    err = rule["error"]
                    raise FakeError(err["class"], err.get("code", "NotYetUsable"), err.get(
                        "message", f"{prop}={value!r} cannot be used yet: created {now - obj.created_at:.1f} s ago"))

    def _natural_key_taken(self, spec: TypeSpec, inst: Instance, props: dict[str, Any]) -> Obj | None:
        if not spec.natural_key:
            return None
        values = [props.get(p) for p in spec.natural_key]
        for obj in self.objects.values():
            if obj.type == spec.name and obj.instance == self._scope(spec, inst):
                if [obj.props.get(p) for p in spec.natural_key] == values:
                    return obj
        return None

    def _computed(self, spec: TypeSpec, obj: Obj) -> None:
        """Read-only attributes the cloud computes: derive expressions (same as
        the planner's), a default Arn, provider-computed values."""
        partition, account, region = obj.instance
        env = {"partition": partition, "account": account, "region": region, "props": obj.props}
        for attr, expr in spec.derive.items():
            obj.props[attr] = evaluate(expr, env)
        if "Arn" in spec.read_only and "Arn" not in spec.derive:
            ident = "/".join(str(obj.identifier[k]) for k in spec.primary)
            obj.props["Arn"] = f"arn:{partition}:fake:{region}:{account}:{spec.short}/{ident}"
        for attr in spec.provider_computed:
            # Provider-computed: recomputed on every write (generation), so an
            # update may change it (PL-09).
            ident = "-".join(str(obj.identifier[k]) for k in spec.primary)
            generation = "" if spec.name in self.stable_computed else f".g{obj.generation}"
            obj.props[attr] = f"{ident}{generation}.{spec.short}.fake.internal"

    # ================================================================ faults

    def _rule_matches(self, rule: dict[str, Any], op: str, type_name: str | None, address: str | None,
                      step: str | None = None) -> bool:
        return (
            rule.get("op") in (None, "*", op)
            and rule.get("step") in (None, step)
            and rule.get("type") in (None, type_name)
            and rule.get("address") in (None, address)
            and rule.get("times", 1) > 0
        )

    def _faults(self, op: str, type_name: str | None, address: str | None, step: str | None = None) -> None:
        for rule in self.fail_rules:
            if rule.get("created"):
                continue  # fails after the create (_failed_after_create)
            if self._rule_matches(rule, op, type_name, address, step):
                rule["times"] -= 1
                err = rule["error"]
                raise FakeError(err["class"], err.get("code", "Injected" + err["class"]),
                                err.get("message", f"injected {err['class']} on {op}"), err.get("retry_after"))
        family = "mutate" if op in MUTATING else "read" if op in READING else op
        for name in (family, "*"):
            bucket = self.throttles.get(name)
            if bucket:
                now = self.clock()
                bucket["tokens"] = min(bucket["rate"], bucket["tokens"] + (now - bucket["at"]) * bucket["rate"])
                bucket["at"] = now
                if bucket["tokens"] < 1:
                    raise FakeError("Throttled", "ThrottlingException", f"rate exceeded on {name}",
                                    retry_after=round(1 / bucket["rate"], 3))
                bucket["tokens"] -= 1

    def _failed_after_create(self, obj: Obj, address: str | None) -> None:
        """``control.fail(created=True)``: the object was created, then the call
        failed. With a definite class it turned out unusable (AWS: a Lambda
        function reaching ``State: Failed`` while the provider waits for it):
        05 § apply, a definite create error leaves no object, so the provider
        deletes it before answering; the fake does too. ``OperationInProgress``
        (the provider stopped waiting for it to settle, at the deadline) and
        ``Transient`` keep it."""
        for rule in self.fail_rules:
            if rule.get("created") and self._rule_matches(rule, "create", obj.type, address):
                rule["times"] -= 1
                err = rule["error"]
                if err["class"] not in ("OperationInProgress", "Transient"):
                    self._remove(obj)
                raise FakeError(err["class"], err.get("code", "Injected" + err["class"]),
                                err.get("message", f"injected {err['class']} after create"), err.get("retry_after"))

    def _lose(self, op: str, type_name: str | None, address: str | None) -> None:
        """After performing the call: fail as if the response were lost (C2)."""
        for rule in self.lose_rules:
            if self._rule_matches(rule, op, type_name, address):
                rule["times"] -= 1
                raise FakeError("Transient", "ResponseLost", f"connection reset after {op} (injected)")

    def crash_rule_for(self, op: str, type_name: str | None, result: dict[str, Any]) -> dict[str, Any] | None:
        """Called by the daemon after a successful call: the crash rule to fire, if any.
        C2 = any call performed; C3 = a call that returned Pending."""
        for rule in self.crash_rules:
            point = rule["point"]
            if point == "C3" and "pending" not in result:
                continue
            if self._rule_matches(rule, op, type_name, None):
                rule["times"] -= 1
                return rule
        return None

    def _log(self, op: str, params: dict[str, Any]) -> None:
        digest = hashlib.sha256(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()[:16]
        auth = self.current_auth or {}
        self.calls_log.append({
            "seq": len(self.calls_log) + 1, "op": op, "type": params.get("type"), "step": params.get("step"),
            "client_token": params.get("client_token"), "args_digest": digest, "at": self.clock(),
            "principal": auth.get("principal"), "phase": auth.get("phase"), "surface": auth.get("surface"),
            # `list`: which selector (by_owner, by_ids…), to count the calls of one kind
            "selector": next(iter(params["selector"]), None) if isinstance(params.get("selector"), dict) else None,
        })

    # ================================================================ credentials (10)

    def check_auth(self, op: str, auth: dict[str, Any] | None, params: dict[str, Any]) -> None:
        """Who makes this call (step 12). ``auth`` is what the provider forwards:
        ``{phase, credentials}`` — the credentials the engine handed it for that
        phase (``UpdateCredentials``), or None (ambient: the account the backend
        config names). Refusals are logged like any call, with their error."""
        self.current_auth = None
        if auth is None:
            return
        creds = auth.get("credentials")
        if creds is None:
            principal = "ambient"
        else:
            principal = str(creds.get("principal") or f"fake:{creds.get('account')}:user/default")
        self.current_auth = {"principal": principal, "phase": auth.get("phase"),
                             "surface": auth.get("surface", "extension")}
        if creds is None:
            return
        error: FakeError | None = None
        session = creds.get("session")
        instance = params.get("instance")
        if principal in self.denied:
            error = FakeError("Forbidden", "AccessDenied", f"{principal} is not authorized to perform {op}")
        elif session and session in self.expired:
            error = FakeError("Transient", "ExpiredToken", "The security token included in the request is expired")
        elif session and session in self.expiring:
            if self.expiring[session] <= 0:
                del self.expiring[session]
                self.expired.add(session)
                error = FakeError("Transient", "ExpiredToken",
                                  "The security token included in the request is expired")
            else:
                self.expiring[session] -= 1
        if error is None and isinstance(instance, dict) and creds.get("account") is not None \
                and str(instance.get("account")) != str(creds["account"]):
            error = FakeError("Forbidden", "AccessDenied",
                              f"credentials of account {creds['account']} cannot act on account {instance.get('account')}")
        if error is not None:
            self._log(op, {k: params.get(k) for k in ("type", "step", "client_token") if params.get(k) is not None})
            self.calls_log[-1]["error"] = error.code
            raise error

    @staticmethod
    def _address_of(tags: Any) -> str | None:
        for key, value in tag_map(tags).items():
            if str(key).endswith("address"):
                return str(value)
        return None

    def _obj_address(self, obj: Obj) -> str | None:
        prop = self._spec(obj.type).tag_property
        return self._address_of(obj.props.get(prop)) if prop else None

    # ================================================================ cloud.* operations

    def whoami(self, credentials: dict[str, Any] | None = None) -> dict[str, Any]:
        credentials = credentials or {}
        self._log("whoami", {})
        if not credentials.get("account"):
            raise FakeError("Forbidden", "InvalidCredentials", "credentials name no account")
        return {
            "principal": credentials.get("principal", f"fake:{credentials['account']}:user/default"),
            "identity": {"partition": credentials.get("partition", "fake"), "account": str(credentials["account"])},
        }

    def config(self, instance: dict[str, Any] | None = None) -> dict[str, Any]:
        inst = _instance(instance) if instance else None
        return {
            "extension": self.extension_by_instance.get(inst, self.extension) if inst else self.extension,
            "profile": self.profiles.get(inst, "aws") if inst else "aws",
            "owned_types": self.owned_types_on,
            "observe_progress": self.observe_progress,  # 05 § observe: control.observe_progress
            "update_applied": True,  # update takes `applied` (PROTOCOL.md)
            "permissions": self.permissions_mode,  # 18: the provider's capability (control.permissions)
            "permissions_inject": self.permissions_inject,
            "impure_functions": list(self.impure_functions),  # 20: control.functions
            "function_hashes": dict(self.function_hashes),
        }

    def create(self, instance: dict[str, Any], type: str, properties: dict[str, Any],
               client_token: str | None = None, *, out_of_band: bool = False) -> dict[str, Any]:
        spec, inst = self._spec(type), _instance(instance)
        props = copy.deepcopy(properties or {})
        tags = props.get(spec.tag_property) if spec.tag_property else None
        if not out_of_band:
            self._log("create", {"type": type, "properties": props, "client_token": client_token})
            self._faults("create", type, self._address_of(tags))
            if self.enforced:
                if spec.assigned == "provider":
                    prospective = {spec.primary[0]: f"{spec.short}-{self.counter + 1:08x}"}
                else:
                    prospective = {k: {**spec.defaults, **props}.get(k) for k in spec.primary}
                self._authorize("create", spec, inst, identifier=prospective, values=props,
                                request_tags=tag_map(tags) if tags else None, new=True)
        given_read_only = (spec.read_only | spec.provider_computed) & props.keys()
        if given_read_only:
            raise FakeError("Invalid", "ReadOnlyProperty", f"read-only properties given: {sorted(given_read_only)}")
        if tags and not spec.tag_on_create and not out_of_band:
            raise FakeError("Invalid", "TagsNotAccepted", f"{type} create takes no tags: tag it afterwards")
        if spec.steps and not out_of_band:
            create_step = next(s for s in spec.steps if s.get("op") == "create")
            allowed = {str(p[0]) for p in create_step["covers"]} | ({spec.tag_property} if spec.tag_on_create else set())
            extra = set(props) - allowed
            if extra:
                raise FakeError("Invalid", "NotInCreateStep", f"{sorted(extra)} are set by later steps, not create")
        self._check_tags(inst, tags)

        if spec.idempotency == "client_token" and client_token:
            for obj in self.objects.values():
                if obj.type == type and obj.client_token == client_token and obj.instance == self._scope(spec, inst):
                    if {k: obj.props.get(k) for k in props if k not in spec.write_only} != {
                        k: v for k, v in props.items() if k not in spec.write_only
                    }:
                        raise FakeError("Invalid", "IdempotentParameterMismatch",
                                        "client token reused with different parameters")
                    return {"done": self._view(obj)}
        writable = {k: v for k, v in props.items() if k not in spec.write_only}
        full = {**spec.defaults, **writable}
        self._validate(spec, {**full, **{k: v for k, v in props.items() if k in spec.write_only}})
        taken = self._natural_key_taken(spec, inst, full)
        if taken is not None and not out_of_band and type in self.returns_existing \
                and all(taken.props.get(k) == v for k, v in full.items() if k != spec.tag_property):
            # control.returns_existing: the object this create would make exists
            # with the same attributes; answered as made (SQS CreateQueue)
            result = {"done": {**self._view(taken), "generated": {}}}
            self._lose("create", type, self._address_of(tags))
            return result
        if taken is not None:
            raise FakeError("AlreadyExists", f"{spec.short}.AlreadyExists",
                            f"{type} with {dict((k, full.get(k)) for k in spec.natural_key)} exists")
        self._check_parent(spec, inst, full)
        if not out_of_band:
            self._check_propagated(spec, full)

        self.counter += 1
        if spec.assigned == "provider":
            full[spec.primary[0]] = f"{spec.short}-{self.counter:08x}"
        identifier = {k: full[k] for k in spec.primary}
        obj = Obj(type, self._scope(spec, inst), identifier, full,
                  {k: v for k, v in props.items() if k in spec.write_only},
                  client_token if spec.idempotency == "client_token" else None,
                  created_at=self.clock())
        generated = {attr: "fks-" + secrets.token_hex(16) for attr in spec.generated_secrets}
        obj.props.update(generated)
        self._computed(spec, obj)
        self.objects[obj.pid] = obj
        self._start_lag(obj, None)
        self._start_list_lag(obj)
        if out_of_band:
            return {"done": self._view(obj)}
        self._failed_after_create(obj, self._address_of(tags))
        if "create" in self._lro(spec):
            obj.status = "creating"
            return {"pending": self._operation("create", obj)}
        result = {"done": {**self._view(obj), "generated": generated}}
        self._lose("create", type, self._address_of(tags))
        return result

    def _lro(self, spec: TypeSpec) -> set[str]:
        return self.lro_ops.get(spec.name, spec.lro)

    def _operation(self, op: str, obj: Obj) -> dict[str, Any]:
        token = f"op-{secrets.token_hex(8)}"
        operation = Operation(token, op, obj, self.lro_polls.get(obj.type, DEFAULT_LRO_POLLS))
        self.operations[token] = operation
        for rule in self.lost_operations:
            if rule["times"] > 0 and rule.get("op") in (None, op) and rule.get("type") in (None, obj.type):
                rule["times"] -= 1
                operation.lost, operation.anonymous = rule, bool(rule.get("anonymous"))
                self._settle_lost(operation)
                break
        if operation.anonymous:
            return {"token": token}
        return {"token": token, "identifier": dict(obj.identifier), "pid": obj.pid}

    def _settle_lost(self, op: Operation) -> None:
        """What became of a lost operation in the cloud (control.lose_operation
        ``outcome``): ``completes`` — it went on and finished (the provider only
        lost its record of it); ``fails`` — it ended leaving nothing (a create's
        object is gone, a delete's object stays)."""
        if op.lost["outcome"] == "completes":
            if op.op == "delete":
                self._remove(op.obj)
            else:
                op.obj.status = "available"
        elif op.op == "create":
            self._remove(op.obj)
        else:
            op.obj.status = "available"

    def poll(self, token: str) -> dict[str, Any]:
        self._log("poll", {"token": token})
        self._faults("poll", None, None)
        op = self.operations.get(token)
        if op is None:
            raise FakeError("NotFound", "OperationNotFound", f"no operation {token}")
        if self.enforced:
            spec = self._spec(op.obj.type)
            self._authorize("poll", spec, op.obj.instance, obj=op.obj)
        if op.lost is not None:
            err = op.lost["error"]
            raise FakeError(err["class"], err.get("code", "OperationLost"),
                            err.get("message", f"operation {token} is unknown to the provider (injected)"),
                            err.get("retry_after"))
        if op.polls_left > 0:
            op.polls_left -= 1
            if op.anonymous:
                return {"pending": {"token": token, "polls_left": op.polls_left}}
            return {"pending": {"token": token, "identifier": dict(op.obj.identifier), "pid": op.obj.pid,
                                "polls_left": op.polls_left}}
        return self._complete(op)

    def _complete(self, op: Operation) -> dict[str, Any]:
        """The operation's outcome, made once (its last poll, or control.settle)."""
        if op.result is None:
            if op.op == "delete":
                self.objects.pop(op.obj.pid, None)
                op.result = {"done": {"pid": op.obj.pid, "deleted": True}}
            else:
                op.obj.status = "available"
                op.result = {"done": self._view(op.obj)}
        return op.result

    def read(self, instance: dict[str, Any], type: str, identifier: dict[str, Any]) -> dict[str, Any]:
        spec, inst = self._spec(type), _instance(instance)
        self._log("read", {"type": type, "identifier": identifier})
        try:
            obj = self._find(spec, inst, identifier)
        except FakeError:
            ghost = self._ghost(spec, inst, identifier)
            if self.enforced:
                self._authorize("read", spec, inst, identifier=identifier, obj=ghost)
            if ghost is None:
                self._faults("read", type, None)  # a failing call fails before it can say "not found"
                raise
            obj = ghost
        else:
            if self.enforced:
                self._authorize("read", spec, inst, obj=obj)
        self._faults("read", type, self._obj_address(obj))
        view = self._missing(obj, self._visible(obj))
        if view is None:
            raise FakeError("NotFound", f"{spec.short}.NotFound", f"{type} {identifier} not found")
        return view

    def _ghost(self, spec: TypeSpec, inst: Instance, identifier: dict[str, Any]) -> Obj | None:
        for obj in self.ghosts.values():
            if obj.type == spec.name and obj.instance == self._scope(spec, inst) and obj.identifier == _ident(spec, identifier):
                if obj.lag_left > 0:
                    return obj
        return None

    def update(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],
               properties: dict[str, Any], step: str | None = None, etag: str | None = None,
               applied: dict[str, Any] | None = None) -> dict[str, Any]:
        """``applied``: the engine's last applied inputs (``Prior.applied``, 05 §
        apply, Nested members), which a cloud that keeps nested members it is
        not sent needs to tell one the program removed from one it never named
        (``config``'s ``update_applied``). Ignored here: each property given
        replaces the stored one whole, so a nested member left out is removed."""
        del applied
        spec, inst = self._spec(type), _instance(instance)
        obj = self._find(spec, inst, identifier)
        self._log("update", {"type": type, "identifier": identifier, "properties": properties, "step": step})
        if self.enforced:
            sent = (properties or {}).get(spec.tag_property) if spec.tag_property else None
            self._authorize("update", spec, inst, obj=obj, step=step, values=properties or {},
                            request_tags=tag_map(sent) if spec.tag_property in (properties or {}) else None)
        self._faults("update", type, self._obj_address(obj), step)
        if obj.status != "available":
            raise FakeError("OperationInProgress", "ResourceBusy", f"{type} {identifier} is {obj.status}")
        if etag is not None and etag != f'"{obj.version}"':
            raise FakeError("PreconditionFailed", "EtagMismatch", f"etag {etag} != \"{obj.version}\"")
        props = copy.deepcopy(properties or {})
        if spec.tag_property in props and spec.tag_api == "separate" and not spec.steps:
            raise FakeError("Invalid", "TagsViaTagApi", f"{type} tags change through tag/untag")
        if spec.steps:
            if step is None:
                raise FakeError("Invalid", "StepRequired", f"{type} is updated one composite step at a time")
            covers = next((s["covers"] for s in spec.steps if s["name"] == step), None)
            if covers is None or step == "create":
                raise FakeError("Invalid", "UnknownStep", f"{type} has no update step {step!r}")
            covered = {str(p[0]) for p in covers}
            if set(props) - covered:
                raise FakeError("Invalid", "NotInStep", f"step {step} covers {sorted(covered)}")
            for prop in covered - set(props):  # absent covered property = reset to default
                props[prop] = None
        read_only = (spec.read_only | spec.provider_computed) & props.keys()
        if read_only:
            raise FakeError("Invalid", "ReadOnlyProperty", f"read-only properties given: {sorted(read_only)}")
        for prop in spec.create_only & props.keys():
            if props[prop] != obj.props.get(prop):
                raise FakeError("Invalid", "CreateOnlyProperty", f"{prop} cannot change after create (replace)")
        if spec.tag_property in props:
            self._check_tags(inst, props[spec.tag_property])
        previous = self._view(obj)
        new_props = dict(obj.props)
        new_write_only = dict(obj.write_only)
        for prop, value in props.items():
            target = new_write_only if prop in spec.write_only else new_props
            if value is None:
                target.pop(prop, None)
                if prop in spec.defaults:
                    new_props[prop] = spec.defaults[prop]
            else:
                target[prop] = value
        self._validate(spec, {k: v for k, v in {**new_props, **new_write_only}.items()
                              if k not in spec.read_only and k not in spec.provider_computed})
        obj.props, obj.write_only = new_props, new_write_only
        obj.version += 1
        obj.generation += 1
        self._computed(spec, obj)
        self._start_lag(obj, previous)
        if "update" in self._lro(spec):
            obj.status = "updating"
            return {"pending": self._operation("update", obj)}
        result = {"done": self._missing(obj, self._written(obj), step=step, result=True)}
        self._lose("update", type, self._obj_address(obj))
        return result

    def delete(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],
               step: str | None = None) -> dict[str, Any]:
        spec, inst = self._spec(type), _instance(instance)
        obj = self._find(spec, inst, identifier)
        self._log("delete", {"type": type, "identifier": identifier, "step": step})
        if self.enforced:
            self._authorize("delete", spec, inst, obj=obj, step=step)
        self._faults("delete", type, self._obj_address(obj))
        if step == "empty":
            if not any(s["name"] == "empty" for s in spec.delete_steps):
                raise FakeError("Invalid", "UnknownStep", f"{type} has no delete step 'empty'")
            return {"done": {"pid": obj.pid, "emptied": True}}
        if obj.status != "available":
            raise FakeError("OperationInProgress", "ResourceBusy", f"{type} {identifier} is {obj.status}")
        for child_type, prop in self.registry.children_of(spec.name):
            if any(o.type == child_type and o.props.get(prop) == obj.identifier[spec.primary[0]]
                   for o in self.objects.values()):
                raise FakeError("DependencyViolation", "HasDependents",
                                f"{type} {identifier} still has {child_type} children")
        if "delete" in self._lro(spec):
            obj.status = "deleting"
            return {"pending": self._operation("delete", obj)}
        self._remove(obj)
        result = {"done": {"pid": obj.pid, "deleted": True}}
        self._lose("delete", type, self._obj_address(obj))
        return result

    def _remove(self, obj: Obj) -> None:
        previous = self._view(obj)
        self.objects.pop(obj.pid, None)
        reads = self.lag_reads.get(obj.type, 0)
        if reads:
            obj.lag_left, obj.lag_view = reads, previous
            self.ghosts[obj.pid] = obj

    def tag(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],
            tags: list[dict[str, Any]]) -> dict[str, Any]:
        spec, inst = self._spec(type), _instance(instance)
        obj = self._find(spec, inst, identifier)
        self._log("tag", {"type": type, "identifier": identifier, "tags": tags})
        if self.enforced:
            self._authorize("tag", spec, inst, obj=obj, request_tags=tag_map(tags))
        self._faults("tag", type, self._address_of(tags) or self._obj_address(obj))
        if not spec.tag_property:
            raise FakeError("Invalid", "NotTaggable", f"{type} has no tags")
        current = tag_map(obj.props.get(spec.tag_property))
        current.update(tag_map(tags))
        merged = tags_in_format(current, spec.ownership.get("tag_format"))
        self._check_tags(inst, merged)
        previous = self._view(obj)
        obj.props[spec.tag_property] = merged
        obj.version += 1
        self._start_lag(obj, previous)
        self._start_list_lag(obj)
        result = {"done": self._written(obj)}
        self._lose("tag", type, self._obj_address(obj))
        return result

    def untag(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],
              keys: list[str]) -> dict[str, Any]:
        spec, inst = self._spec(type), _instance(instance)
        obj = self._find(spec, inst, identifier)
        self._log("untag", {"type": type, "identifier": identifier, "keys": keys})
        if self.enforced:
            self._authorize("untag", spec, inst, obj=obj, request_tag_keys=keys)
        self._faults("untag", type, self._obj_address(obj))
        if not spec.tag_property:
            raise FakeError("Invalid", "NotTaggable", f"{type} has no tags")
        previous = self._view(obj)
        kept = {k: v for k, v in tag_map(obj.props.get(spec.tag_property)).items() if k not in keys}
        obj.props[spec.tag_property] = tags_in_format(kept, spec.ownership.get("tag_format"))
        obj.version += 1
        self._start_lag(obj, previous)
        self._start_list_lag(obj)
        return {"done": self._written(obj)}

    def list(self, instance: dict[str, Any], type: str, selector: dict[str, Any],
             next_token: str | None = None) -> dict[str, Any]:
        """``items`` plus, for ``by_ids``, the ``absent`` identifiers; ``done``
        marks the selector complete. One page, unless ``control.list_pages``
        splits a listing selector's answer: its pages but the last answer no
        item and a ``next_token``, sent back for the next page (an owner
        listing filtering a large type's pages, Cloud Control's ListResources)."""
        spec, inst = self._spec(type), _instance(instance)
        self._log("list", {"type": type, "selector": selector, **({"next_token": next_token} if next_token else {})})
        if self.enforced:
            self._authorize("list", spec, inst, selector=next(iter(selector), None) if selector else None)
        self._faults("list", type, None)
        if not spec.bulk:
            raise FakeError("Invalid", "NoListApi", f"{type} has no list API: read resources one by one")
        if len(selector) != 1:
            raise FakeError("Invalid", "BadSelector", "exactly one selector")
        (kind, arg), = selector.items()
        if kind not in spec.selectors and kind != "inventory":
            raise FakeError("Invalid", "UnsupportedSelector", f"{type} does not support {kind}")
        pages = self.list_pages.get(type, self.list_pages.get(None, 1)) if kind in LISTINGS else 1
        page = int(next_token or 0) + 1
        if page < pages:
            return {"items": [], "absent": [], "next_token": str(page)}
        scope = self._scope(spec, inst)
        pool = [o for o in self.objects.values() if o.type == type and o.instance == scope]
        pool += [g for g in self.ghosts.values() if g.type == type and g.instance == scope and g.lag_left > 0]
        absent: list[dict[str, Any]] = []
        if kind == "by_ids":
            wanted = [_ident(spec, i) for i in arg]
            chosen = [o for o in pool if o.identifier in wanted]
            absent = [i for i in wanted if i not in [o.identifier for o in chosen]]
        elif kind == "by_owner":
            want = arg.get("tags", {})
            chosen = [o for o in pool if all(
                tag_map(o.props.get(spec.tag_property)).get(k) == v for k, v in want.items())]
        elif kind == "children_of":
            parents = self.registry.collections.get(type, [])
            prop = next((p for parent, p, _ in parents if parent == arg.get("parent_type", parents[0][0] if parents else None)), None)
            chosen = [o for o in pool if prop and o.props.get(prop) == arg.get("parent_id")]
        elif kind == "by_natural_key":
            chosen = [o for o in pool if any(all(o.props.get(k) == v for k, v in key.items()) for key in arg)]
        elif kind == "inventory":
            # 06 `inventory`: existing resources NOT managed by any stack, filtered
            # by `by_ids: [identifier]` or `tags: {k: v}` (step 12).
            arg = arg or {}
            wanted_ids = [_ident(spec, i) for i in arg.get("by_ids", [])]
            want_tags = arg.get("tags", {})

            def unowned(o: Obj) -> bool:
                return not any(str(k).startswith(("buldoz:", "buldoz-"))
                               for k in tag_map(o.props.get(spec.tag_property))) if spec.tag_property else True

            chosen = [o for o in pool if unowned(o)
                      and (not wanted_ids or o.identifier in wanted_ids)
                      and all(tag_map(o.props.get(spec.tag_property)).get(k) == v for k, v in want_tags.items())]
        elif kind == "unowned_since":
            since = float(arg.get("since", 0))
            prefixes = tuple(arg.get("marker_prefixes", ["buldoz:", "buldoz-"]))
            chosen = [o for o in pool if o.created_at >= since and not any(
                str(k).startswith(prefixes) for k in tag_map(o.props.get(spec.tag_property)))]
        else:
            raise FakeError("Invalid", "UnknownSelector", kind)
        items = []
        for obj in sorted(chosen, key=lambda o: o.pid):
            # by_ids reads by identifier: no search index; a natural-key lookup only when it lags too
            searched = kind != "by_ids" and (kind != "by_natural_key" or obj.type in self.list_lag_lookups)
            if searched and not self._listed(obj):
                continue
            view = self._missing(obj, self._visible(obj))
            if view is not None:
                items.append(view)
            elif kind == "by_ids":
                absent.append(dict(obj.identifier))
        return {"items": items, "absent": absent, "done": True}

    def owned_types(self, instance: dict[str, Any], tags: dict[str, str]) -> dict[str, Any]:
        """A provider-wide tag index (05 § owned_types; AWS: the Resource Groups
        Tagging API): ``types`` holding an object of ``instance`` (its global
        scope included) that carries every ``tags`` pair, and ``complete_for``:
        every taggable type the index covers (``control.owned_types`` removes
        some). One call, whatever the number of types."""
        inst = _instance(instance)
        self._log("owned_types", {"tags": tags})
        if self.enforced:
            self._authorize("owned_types", None, inst)
        self._faults("owned_types", None, None)
        if not self.owned_types_on:
            raise FakeError("Invalid", "NoTagIndex", "the tag index is switched off (control.owned_types)")
        found: set[str] = set()
        for obj in self.objects.values():
            spec = self._spec(obj.type)
            if not spec.tag_property or obj.instance != self._scope(spec, inst):
                continue
            # what a lagging read would still show (lag is not consumed here)
            props = (obj.lag_view or {}).get("properties") if obj.lag_left > 0 else obj.props
            if props is not None and all(tag_map(props.get(spec.tag_property)).get(k) == v
                                         for k, v in tags.items()):
                found.add(obj.type)
        covered = [name for name, spec in self.registry.types.items()
                   if spec.tag_property and name not in self.owned_incomplete]
        return {"types": sorted(found), "complete_for": sorted(covered)}

    def find_by_token(self, instance: dict[str, Any], type: str, client_token: str) -> dict[str, Any]:
        """Objects created with this idempotency token (EC2 `client-token` filter)."""
        spec, inst = self._spec(type), _instance(instance)
        self._log("find_by_token", {"type": type, "client_token": client_token})
        if self.enforced:
            self._authorize("find_by_token", spec, inst)
        scope = self._scope(spec, inst)
        items = [v for o in sorted(self.objects.values(), key=lambda o: o.pid)
                 if o.type == type and o.instance == scope and o.client_token == client_token
                 and self._listed(o) and (v := self._visible(o)) is not None]
        return {"items": items}

    def events(self, instance: dict[str, Any], cursor: str = "", types: list[str] | None = None) -> dict[str, Any]:
        """Out-of-band changes of objects of ``instance`` after ``cursor``
        (05 § events). Empty cursor: start from now (no events)."""
        partition, account, region = _instance(instance)
        self._log("events", {"cursor": cursor})
        if self.enforced:
            self._authorize("events", None, None)
        last = self.changes_floor + len(self.changes)
        if not cursor:
            return {"events": [], "cursor": str(last), "cursor_expired": False}
        try:
            since = int(cursor)
        except ValueError:
            raise FakeError("Invalid", "BadCursor", f"not a cursor: {cursor!r}") from None
        if since < self.changes_floor:
            return {"events": [], "cursor": str(last), "cursor_expired": True}
        out = []
        for change in self.changes:
            parts = change["pid"].split("/")
            if change["seq"] <= since or parts[1:3] != [partition, account] or parts[3] not in (region, "-"):
                continue
            if types and parts[4] not in types:
                continue
            out.append({"seq": change["seq"], "pid": change["pid"], "kind": change["kind"], "at": change["at"]})
        return {"events": out, "cursor": str(last), "cursor_expired": False}

    def put_secret(self, uri: str, value: str, tags: dict[str, str] | None = None) -> dict[str, Any]:
        self._log("put_secret", {"uri": uri})
        if self.enforced:
            self._authorize("put_secret", None, None, resource=uri)
        self._faults("put_secret", None, None)
        current = self.secrets.get(uri)
        self.secrets[uri] = {"value": value, "tags": dict(tags or {}),
                             "version": (current["version"] + 1) if current else 1}
        return {"version": self.secrets[uri]["version"]}

    def secret_meta(self, uri: str) -> dict[str, Any]:
        """Tags and version of a secret, never its value (03 § Recover, sink)."""
        self._log("secret_meta", {"uri": uri})
        if self.enforced:
            self._authorize("secret_meta", None, None, resource=uri)
        current = self.secrets.get(uri)
        if current is None:
            return {"exists": False}
        return {"exists": True, "tags": dict(current["tags"]), "version": current["version"]}

    def get_secret(self, uri: str) -> dict[str, Any]:
        self._log("get_secret", {"uri": uri})
        if self.enforced:
            self._authorize("get_secret", None, None, resource=uri)
        if uri not in self.secrets:
            raise FakeError("NotFound", "SecretNotFound", f"no secret {uri}")
        return dict(self.secrets[uri])

    # ---------------------------------------------------------------- permissions (18, M7.2)

    def _authorize(self, op: str, spec: TypeSpec | None, inst: Instance | None, *, identifier: Any = None,
                   obj: Obj | None = None, step: str | None = None, selector: str | None = None,
                   values: dict[str, Any] | None = None, request_tags: dict[str, str] | None = None,
                   request_tag_keys: list[str] | None = None, resource: Any = ..., new: bool = False,
                   context: dict[str, str] | None = None) -> None:
        """control.enforce_permissions: what this call needs (actions × its
        resource, permissions.py) is logged on the call; a principal held to
        a document (statements) is refused (``Forbidden``, the call logged
        with the action and resource) unless a statement grants each one with
        its conditions holding — request tags and tag keys as sent, the
        object's tags as they are. ◆ A missing object has no tags to test:
        ``resource_tag`` conditions are not evaluated (the call then fails
        NotFound, as it would)."""
        if spec is not None:
            needed = [a for a, _ in perm.actions(spec, op, step=step, selector=selector, values=values)]
            if resource is ...:
                if op in ("list", "find_by_token"):
                    resource = None
                else:
                    target = obj.identifier if obj is not None else identifier
                    resource = perm.resource_name(spec, (inst or ("", "", ""))[1], target or {})
        else:
            needed = [perm.UNTYPED[op]]
            resource = None if resource is ... else resource
        entry = self.calls_log[-1] if self.calls_log else None
        if entry is not None:
            entry["needs"] = [{"action": a, "resource": resource} for a in needed]
        principal = (self.current_auth or {}).get("principal")
        statements = self.enforced.get(principal) if principal else None
        if statements is None:
            return
        if obj is not None:
            resource_tags: dict[str, str] | None = (
                tag_map(obj.props.get(spec.tag_property)) if spec is not None and spec.tag_property else {})
        else:
            resource_tags = {} if new else None
        if resource_tags is None:
            statements = [{**s, "conditions": [c for c in s["conditions"] if c.get("kind") != "resource_tag"]}
                          for s in statements]
        keys = list(request_tag_keys) if request_tag_keys is not None else list(request_tags or {})
        for action in needed:
            if allows(statements, action, resource, request_tags=request_tags or {}, request_tag_keys=keys,
                      resource_tags=resource_tags or {}, context=context or {}) is None:
                if entry is not None:
                    entry.update(error="AccessDenied", action=action, resource=resource)
                raise FakeError("Forbidden", "AccessDenied",
                                f"{principal} is not authorized to perform {action} on {resource or '*'}")

    @staticmethod
    def _condition_set(conditions: list[dict[str, Any]]) -> set[str]:
        out = set()
        for cond in conditions or []:
            c = dict(cond)
            for key in ("values", "keys"):
                if key in c:
                    c[key] = sorted(str(v) for v in c[key])
            out.add(json.dumps(c, sort_keys=True))
        return out

    @staticmethod
    def _guards_met(conditions: list[dict[str, Any]], req: dict[str, Any]) -> list[dict[str, Any]]:
        """A statement's conditions less the marker guards (``request_tag_keys``
        ``disjoint``: render ``guard_markers``) the requirement meets: its
        calls set no request tag on those keys (a requirement names, as
        ``request_tag`` conditions, every marker its calls write: 18 §
        Ownership conditions)."""
        written = {c.get("key") for c in req.get("conditions") or [] if c.get("kind") == "request_tag"}
        return [c for c in conditions if not (c.get("kind") == "request_tag_keys" and c.get("op") == "disjoint"
                                              and not written & set(c.get("keys") or []))]

    def simulate(self, principal: str, requirements: list[dict[str, Any]]) -> dict[str, Any]:
        """18 § check, the fake's checking API (like iam:SimulatePrincipalPolicy):
        each requirement against ``principal``'s enforced statements — allowed
        when one has its action, a selector covering its resource and a subset
        of its conditions; no document enforced: allowed (the fake allows
        all); ``control.check_answer`` forces a decision."""
        self._log("simulate", {"principal": principal})
        if self.enforced:
            self._authorize("simulate", None, None, resource=None)
        statements = self.enforced.get(principal)
        results = []
        for index, req in enumerate(requirements):
            forced = next((r for r in self.check_answers
                           if all(req.get(k) == v for k, v in (r.get("match") or {}).items())), None)
            if forced is not None:
                decision = forced["decision"]
                results.append({"index": index, "decision": decision, "reason": forced.get("reason") or
                                "forced (control.check_answer)",
                                **({"denied_by": forced.get("denied_by", "not_granted")} if decision == "denied"
                                   else {}), "missing_context": forced.get("missing_context") or []})
                continue
            if statements is None:
                results.append({"index": index, "decision": "allowed", "reason": "no document enforced"})
                continue
            wanted = self._condition_set(req.get("conditions") or [])
            match = next((n for n, s in enumerate(statements) if s["action"] == req.get("action")
                          and selector_covers(s["resource"], req.get("resource") or {"any": True})
                          and self._condition_set(self._guards_met(s["conditions"], req)) <= wanted), None)
            if match is None:
                results.append({"index": index, "decision": "denied", "denied_by": "not_granted",
                                "reason": "not granted by any statement (implicit deny)"})
            else:
                results.append({"index": index, "decision": "allowed", "matched": f"statement {match + 1}",
                                "reason": "granted"})
        return {"principal": principal, "results": results}

    # ---------------------------------------------------------------- fake KMS (15 § Keys)

    def _kms(self, op: str, key_uri: str, context: dict[str, str]) -> tuple[bytes, bytes]:
        """(key material, associated data) for ``key_uri`` under ``context``;
        refuses a principal restricted to other stacks (kms:EncryptionContext)."""
        self._log(op, {"key_uri": key_uri})
        if self.enforced:
            self._authorize(op, None, None, resource=key_uri,
                            context={perm.CONTEXT_KEY + k: str(v) for k, v in context.items()})
        self._faults(op, None, None)
        principal = (self.current_auth or {}).get("principal")
        allowed = self.kms_restrictions.get(principal) if principal else None
        if allowed is not None and context.get("stack") not in allowed:
            raise FakeError("Forbidden", "AccessDeniedException",
                            f"{principal} is not authorized to use {key_uri} with stack {context.get('stack')!r}")
        key = self.kms_keys.setdefault(key_uri, secrets.token_bytes(32))
        return key, json.dumps(context, sort_keys=True, separators=(",", ":")).encode()

    def kms_wrap(self, key_uri: str, plaintext: str, context: dict[str, str] | None = None) -> dict[str, Any]:
        """Encrypt ``plaintext`` (base64) under ``key_uri`` bound to ``context``."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key, aad = self._kms("kms_wrap", key_uri, dict(context or {}))
        nonce = secrets.token_bytes(12)
        blob = nonce + AESGCM(key).encrypt(nonce, base64.b64decode(plaintext), aad)
        return {"wrapped": base64.b64encode(blob).decode()}

    def kms_unwrap(self, key_uri: str, wrapped: str, context: dict[str, str] | None = None) -> dict[str, Any]:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key, aad = self._kms("kms_unwrap", key_uri, dict(context or {}))
        blob = base64.b64decode(wrapped)
        try:
            plain = AESGCM(key).decrypt(blob[:12], blob[12:], aad)
        except InvalidTag:
            raise FakeError("Invalid", "InvalidCiphertextException",
                            "the ciphertext or its encryption context does not match") from None
        return {"plaintext": base64.b64encode(plain).decode()}

    # ================================================================ control.* operations

    def _by_pid(self, pid: str) -> Obj:
        if pid not in self.objects:
            raise FakeError("NotFound", "NoSuchPid", f"no object {pid}")
        return self.objects[pid]

    def control_mutate(self, pid: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Out-of-band change (drift): bypasses every rule except schema validity."""
        obj = self._by_pid(pid)
        spec = self._spec(obj.type)
        previous = self._view(obj)
        for prop, value in patch.items():
            if value is None:
                obj.props.pop(prop, None)
            else:
                obj.props[prop] = value
        obj.version += 1
        obj.generation += 1
        self._computed(spec, obj)
        self._start_lag(obj, previous)
        self._change(pid, "changed")
        return self._view(obj)

    def control_delete(self, pid: str) -> dict[str, Any]:
        self._remove(self._by_pid(pid))
        self._change(pid, "deleted")
        return {"deleted": pid}

    def _change(self, pid: str, kind: str) -> None:
        self.changes.append({"seq": self.changes_floor + len(self.changes) + 1, "pid": pid, "kind": kind,
                             "at": self.clock()})

    def control_kms_restrict(self, principal: str, stacks: list[str] | None) -> dict[str, Any]:
        """Fake KMS key policy: ``principal`` may wrap/unwrap only with an
        encryption context naming one of ``stacks`` (None: lift the restriction)."""
        if stacks is None:
            self.kms_restrictions.pop(principal, None)
        else:
            self.kms_restrictions[principal] = set(stacks)
        return {}

    def control_enforce_permissions(self, principal: str, document: Any = None) -> dict[str, Any]:
        """18 § Conformance: every later call by ``principal`` is authorized
        against ``document`` (a rendered ``fake-document``, its content, a
        list of them, or neutral requirements); None: allow all again."""
        if document is None:
            self.enforced.pop(principal, None)
        else:
            self.enforced[principal] = perm.statements_of(document)
        return {"statements": len(self.enforced.get(principal, []))}

    def control_permissions(self, mode: str = "on", inject: dict[str, Any] | None = None) -> dict[str, Any]:
        """18 § Conformance: the provider serves the capability (``on``), not
        at all (``off``: registry fallback), or without render / check;
        ``inject`` (◆): a requirement the provider adds to every answer of
        its ``phase`` (a write for ``observe``: the phase-violation test)."""
        if mode not in ("on", "off", "render_off", "check_off"):
            raise FakeError("Invalid", "BadMode", f"permissions mode {mode!r}")
        self.permissions_mode, self.permissions_inject = mode, inject
        return {}

    def control_functions(self, impure: list[str] | None = None,
                          hashes: dict[str, str | None] | None = None) -> dict[str, Any]:
        """20 (FN3): ``impure``: the provider's functions of those names
        (bare or ``fake::`` refs) answer differently at each call — the
        purity kit must fail naming them (FN-09); ``[]`` clears. ``hashes``:
        ``{ref: hash}`` the provider's ``Describe`` names instead of its
        entry's hash (FN-11); a null hash restores one."""
        if impure is not None:
            self.impure_functions = [str(n).split("::", 1)[-1] for n in impure]
        for ref, h in (hashes or {}).items():
            if h is None:
                self.function_hashes.pop(ref, None)
            else:
                self.function_hashes[ref] = h
        return {"impure": list(self.impure_functions), "hashes": dict(self.function_hashes)}

    def control_check_answer(self, match: dict[str, Any] | None = None, decision: str = "unknown",
                             denied_by: str | None = None, reason: str | None = None,
                             missing_context: list[str] | None = None) -> dict[str, Any]:
        """18 § Conformance: force the check decision of every requirement
        whose fields equal ``match``'s (``action``, ``phase``, ``resource``…);
        no ``match``: forget every forced decision."""
        if match is None:
            self.check_answers = []
            return {}
        if decision not in ("allowed", "denied", "unknown"):
            raise FakeError("Invalid", "BadDecision", f"decision {decision!r}")
        self.check_answers.append({"match": dict(match), "decision": decision, "denied_by": denied_by,
                                   "reason": reason, "missing_context": list(missing_context or [])})
        return {}

    def control_deny_credentials(self, principal: str) -> dict[str, Any]:
        """Every later call made with ``principal``'s credentials → ``Forbidden``."""
        self.denied.add(principal)
        return {}

    def control_expire_credentials(self, session: str, after: int = 0) -> dict[str, Any]:
        """Credentials carrying ``session`` expire after ``after`` more calls:
        then every call with them → ``Transient``/``ExpiredToken`` (10 § Expiry)."""
        self.expiring[session] = int(after)
        return {}

    def control_events_expire(self) -> dict[str, Any]:
        """Drop the change history: every cursor handed out so far is expired."""
        self.changes_floor += len(self.changes) + 1
        self.changes = []
        return {}

    def control_create(self, instance: dict[str, Any], type: str, properties: dict[str, Any]) -> dict[str, Any]:
        return self.create(instance, type, properties, out_of_band=True)["done"]

    def control_fail(self, op: str, error: str | dict[str, Any], type: str | None = None,
                     address: str | None = None, times: int = 1, step: str | None = None,
                     created: bool = False) -> dict[str, Any]:
        """The next ``times`` matching calls fail with ``error``; ``created``
        (``op: create`` only): after the object was made, which is then rolled
        back (_failed_after_create)."""
        err = {"class": error} if isinstance(error, str) else dict(error)
        if err.get("class") not in ERROR_CLASSES:
            raise FakeError("Invalid", "BadErrorClass", f"unknown error class {err.get('class')!r}")
        if created and op != "create":
            raise FakeError("Invalid", "BadRule", "created=True applies to op create only")
        self.fail_rules.append({"op": op, "type": type, "address": address, "times": int(times), "error": err,
                                "step": step, "created": bool(created)})
        return {"rules": len(self.fail_rules)}

    def control_lose_response(self, op: str, type: str | None = None, times: int = 1) -> dict[str, Any]:
        self.lose_rules.append({"op": op, "type": type, "address": None, "times": int(times)})
        return {"rules": len(self.lose_rules)}

    def control_crash_at(self, point: str, op: str | None = None, type: str | None = None,
                         times: int = 1) -> dict[str, Any]:
        if point not in ("C2", "C3"):
            raise FakeError("Invalid", "BackendSidePointsOnly",
                            "the fake triggers C2/C3 only; engine-side points use BULDOZ_FAULT (07 § Fault hooks)")
        self.crash_rules.append({"point": point, "op": op, "type": type, "address": None, "times": int(times)})
        return {"rules": len(self.crash_rules)}

    def control_lag(self, type: str, reads: int, results: bool = False) -> dict[str, Any]:
        """After each write, the next ``reads`` reads of the object return its
        previous state; ``results``: the write's own result too (a provider
        that reads back after writing, like the AWS one, reads a stale replica)."""
        self._spec(type)
        self.lag_reads[type] = int(reads)
        (self.lag_results.add if results else self.lag_results.discard)(type)
        return {}

    def control_missing(self, type: str, property: str, step: str | None = None, results: int = 1,
                        reads: int = 0) -> dict[str, Any]:
        """A replica that has not got ``property``: the next ``results`` update
        results of ``type`` (of the composite step ``step`` when given) lack it,
        then the next ``reads`` reads of that object — S3 answering
        NoSuchLifecycleConfiguration to the cors step's read-back after the
        lifecycle step's put, then to the next run's reads (buldoz-aws nightly
        of 12-24, engine EN-58)."""
        self._spec(type)
        self.missing_rules.append({"type": type, "property": property, "step": step,
                                   "results": int(results), "reads": int(reads)})
        return {"rules": len(self.missing_rules)}

    def control_propagation(self, type: str, property: str, seconds: float | None,
                            error: str | dict[str, Any] = "Invalid") -> dict[str, Any]:
        """A create of ``type`` whose ``property`` names an object (an
        identifier value or its Arn) created less than ``seconds`` ago fails
        with ``error``, however many times it is sent; ``seconds: null`` clears."""
        self._spec(type)
        if seconds is None:
            self.propagations.pop((type, property), None)
            return {}
        err = {"class": error} if isinstance(error, str) else dict(error)
        if err.get("class") not in ERROR_CLASSES:
            raise FakeError("Invalid", "BadErrorClass", f"unknown error class {err.get('class')!r}")
        self.propagations[(type, property)] = {"seconds": float(seconds), "error": err}
        return {}

    def control_list_lag(self, type: str, lists: int, lookups: bool = True) -> dict[str, Any]:
        """A created (or retagged) object of ``type`` is missing from the next
        ``lists`` list calls (every selector but ``by_ids``) while reads by
        identifier see it: a search index behind the object store (SQS
        ListQueues / ListQueueTags right after CreateQueue, M4 night of 12-16).
        ``lookups=False``: a lookup by natural key (``by_natural_key``) sees it
        at once (SQS GetQueueUrl, which ListQueues' lag does not reach:
        buldoz-aws night of 12-17)."""
        self._spec(type)
        self.list_lags[type] = int(lists)
        (self.list_lag_lookups.add if lookups else self.list_lag_lookups.discard)(type)
        return {}

    def control_throttle(self, family: str, rate: float | None) -> dict[str, Any]:
        if rate is None:
            self.throttles.pop(family, None)
        else:
            self.throttles[family] = {"rate": float(rate), "tokens": float(rate), "at": self.clock()}
        return {}

    def control_owned_types(self, on: bool = True, incomplete: list[str] | None = None) -> dict[str, Any]:
        """Serve the tag index (``on``) and leave ``incomplete`` types out of its coverage."""
        self.owned_types_on = bool(on)
        self.owned_incomplete = set(incomplete or [])
        return {}

    def control_observe_progress(self, on: bool = True) -> dict[str, Any]:
        """``on``: the provider declares ``capabilities.observe_progress`` (05 §
        observe, silence timeout; the default); off: an older provider, whose
        stream keeps the call timeout as a whole."""
        self.observe_progress = bool(on)
        return {}

    def control_list_pages(self, pages: int | None, type: str | None = None) -> dict[str, Any]:
        """Listings (``by_owner``, ``children_of``, ``unowned_since``,
        ``inventory``) of ``type`` (every type when omitted) answer in ``pages``
        pages, every one but the last empty; with ``control.latency(op=list)``
        each page takes that long: a long listing that keeps progressing
        (``None`` or 1: one page)."""
        if pages and int(pages) > 1:
            self.list_pages[type] = int(pages)
        else:
            self.list_pages.pop(type, None)
        return {}

    def control_latency(self, op: str, seconds: float | None, times: int | None = None) -> dict[str, Any]:
        """Every ``cloud.<op>`` call takes ``seconds`` more; with ``times``, only the
        next ``times`` calls (a Cloud Control handler slow once, cold: real AWS,
        12-25, a ListResources answered after ~38 s)."""
        self.latency_left.pop(op, None)
        if seconds:
            self.latency[op] = float(seconds)
            if times is not None:
                self.latency_left[op] = int(times)
        else:
            self.latency.pop(op, None)
        return {}

    def take_latency(self, op: str) -> float:
        """The extra seconds this ``op`` call takes (control.latency), one of
        ``times`` used up (the daemon calls it under the cloud lock)."""
        delay = self.latency.get(op, 0.0)
        if delay and op in self.latency_left:
            self.latency_left[op] -= 1
            if self.latency_left[op] <= 0:
                del self.latency_left[op]
                self.latency.pop(op, None)
        return delay

    def control_lro(self, type: str, polls: int, ops: list[str] | None = None) -> dict[str, Any]:
        """``polls`` before an operation of ``type`` completes; ``ops``: which of
        create/update/delete answer Pending (default: the registry's ``lro``)."""
        self._spec(type)
        self.lro_polls[type] = int(polls)
        if ops is not None:
            bad = set(ops) - {"create", "update", "delete"}
            if bad:
                raise FakeError("Invalid", "BadRule", f"lro ops are create, update, delete: not {sorted(bad)}")
            self.lro_ops[type] = set(ops)
        return {}

    def control_lose_operation(self, error: str | dict[str, Any] = "Transient", op: str | None = None,
                               type: str | None = None, times: int = 1, outcome: str = "completes",
                               anonymous: bool = False) -> dict[str, Any]:
        """The next ``times`` long-running operations (of ``op``/``type``) are
        lost by the provider: every poll of their token answers ``error`` (a
        provider restarted and lost its in-memory record of the request; Cloud
        Control's ``FAILED`` status with a retryable ``ErrorCode``). ``outcome``:
        what became of the operation in the cloud — ``completes`` (it finished)
        or ``fails`` (it left nothing: a create's object is gone, a delete's
        object stays; not for an update, whose writes the fake does not undo).
        ``anonymous``: its Pending answers carry no identifier (a Cloud Control
        create whose identifier is not known yet)."""
        err = {"class": error} if isinstance(error, str) else dict(error)
        if err.get("class") not in ERROR_CLASSES:
            raise FakeError("Invalid", "BadErrorClass", f"unknown error class {err.get('class')!r}")
        if outcome not in ("completes", "fails") or (outcome == "fails" and op not in ("create", "delete")):
            raise FakeError("Invalid", "BadRule", "outcome: completes, or fails for a create or a delete")
        if op not in (None, "create", "update", "delete"):
            raise FakeError("Invalid", "BadRule", f"op {op!r}: create, update or delete")
        self.lost_operations.append({"op": op, "type": type, "times": int(times), "error": err,
                                     "outcome": outcome, "anonymous": bool(anonymous)})
        return {"rules": len(self.lost_operations)}

    def control_profile(self, instance: dict[str, Any], name: str) -> dict[str, Any]:
        if name not in PROFILES:
            raise FakeError("Invalid", "UnknownProfile", f"profile must be one of {sorted(PROFILES)}")
        self.profiles[_instance(instance)] = name
        return {}

    def control_extension(self, on: bool, instance: dict[str, Any] | None = None) -> dict[str, Any]:
        if instance:
            self.extension_by_instance[_instance(instance)] = bool(on)
        else:
            self.extension = bool(on)
        return {}

    def control_stable_computed(self, type: str, on: bool = True) -> dict[str, Any]:
        """Provider-computed attributes of ``type`` keep their value across
        writes (PL-08: a may-change value that does not)."""
        (self.stable_computed.add if on else self.stable_computed.discard)(type)
        return {}

    def control_returns_existing(self, type: str, on: bool = True) -> dict[str, Any]:
        """A create of ``type`` (a natural key) whose object exists with the
        same attributes (tags aside) answers that object instead of
        ``AlreadyExists`` (SQS ``CreateQueue``: same name and attributes → the
        existing queue's URL); different attributes still answer
        ``AlreadyExists``."""
        spec = self._spec(type)
        if not spec.natural_key:
            raise FakeError("Invalid", "BadRule", f"{type} has no natural key")
        (self.returns_existing.add if on else self.returns_existing.discard)(type)
        return {}

    def control_respell(self, type: str, property: str, how: str | None = None) -> dict[str, Any]:
        """Reads (and mutation results) return ``property`` of ``type`` spelled
        ``how`` (upper | lower | cidr | reverse | trailing_dot | json_spaced |
        ``omit:<key>=<value>``: every nested ``<key>`` holding ``<value>`` left
        out, as AWS Budgets leaves out ``ThresholdType: PERCENTAGE``); the
        stored value is unchanged. ``how: null`` clears."""
        self._spec(type)
        allowed = ("upper", "lower", "cidr", "reverse", "trailing_dot", "json_spaced")
        if how is None:
            self.respellings.pop((type, property), None)
        elif how not in allowed and not re.fullmatch(r"omit:[^=]+=.*", how):
            raise FakeError("Fatal", "BadRequest", f"respell {how!r}: one of {', '.join(allowed)}")
        else:
            self.respellings[(type, property)] = how
        return {}

    def control_reset(self) -> dict[str, Any]:
        return self.reset()

    def control_settle(self) -> dict[str, Any]:
        """Time passes (the simulation between two steps, docs/plan/simulation.md):
        lagging reads and searches catch up, and every operation in flight
        completes as its last poll would (a real LRO runs on without being
        polled). The rules stay."""
        for obj in self.objects.values():
            obj.lag_left, obj.lag_view, obj.list_lag_left = 0, None, 0
        self.ghosts = {}
        for op in self.operations.values():
            op.polls_left = 0
            self._complete(op)
        return {}

    def control_calm(self) -> dict[str, Any]:
        """The faults stop, the objects stay (the simulation's final phase):
        ``settle``, and the fail, lose and crash rules, read and list lags,
        throttles, latencies and ``lro`` lengths are cleared."""
        self.fail_rules, self.lose_rules, self.crash_rules = [], [], []
        self.lag_reads, self.lag_results, self.list_lags, self.list_lag_lookups = {}, set(), {}, set()
        self.throttles, self.lro_polls, self.latency, self.propagations = {}, {}, {}, {}
        self.latency_left, self.list_pages = {}, {}
        self.missing_rules = []
        return self.control_settle()

    def control_calls(self, since: int = 0) -> list[dict[str, Any]]:
        return [c for c in self.calls_log if c["seq"] > since]

    def control_objects(self, type: str | None = None) -> list[dict[str, Any]]:
        """Every object with its hidden fields (test inspection only)."""
        return [
            {**self._view(o), "write_only": dict(o.write_only), "all_properties": dict(o.props)}
            for o in sorted(self.objects.values(), key=lambda o: o.pid)
            if type is None or o.type == type
        ]


def _ident(spec: TypeSpec, identifier: dict[str, Any]) -> dict[str, Any]:
    missing = [k for k in spec.primary if k not in (identifier or {})]
    if missing:
        raise FakeError("Invalid", "BadIdentifier", f"{spec.name} identifier needs {spec.primary}")
    return {k: identifier[k] for k in spec.primary}
