"""The reconciler's records in the store (17 § Enrollment and configuration,
§ Status and health, § State additions): store documents
``reconcile/<stack>/enrollment`` (authoritative, written only by
``bdz reconcile enroll|unenroll``) and ``reconcile/<stack>/status`` (cache,
rebuildable from ``runs``)."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from buldoz_store.api import Conflict, NotFound

from ..observe import parse_duration

__all__ = ["EnrollmentError", "ReconcileConfig", "delete_records", "enrollment_key", "load_config", "make_enrollment",
           "read_enrollment", "read_status", "status_key", "update_status", "write_enrollment"]

ENROLLMENT_VERSION = 1
STATUS_VERSION = 1
_DOC_ATTEMPTS = 20


class EnrollmentError(ValueError):
    pass


def enrollment_key(stack: str) -> str:
    return f"reconcile/{stack}/enrollment"


def status_key(stack: str) -> str:
    return f"reconcile/{stack}/status"


# --------------------------------------------------------------------------- enrollment


def make_enrollment(*, stack: str, git: str, ref: str = "main", path: str = ".", credentials: str | None = None,
                    lock: str = "repo", watch: list[str] | None = None, floor_gate: str | None = None,
                    floor_self_heal: bool | None = None, floor_prune: bool | None = None,
                    trust_domain: str = "default", enrolled_at: str, enrolled_by: str) -> dict[str, Any]:
    """The enrollment record, checked. ``lock: managed`` needs M6.5."""
    from buldoz_core.ir import ir_schema

    if not re.match(ir_schema()["$defs"]["stack"]["pattern"], stack):
        raise EnrollmentError(f"stack {stack!r} is not a valid stack name (01)")
    if not git:
        raise EnrollmentError("--source: the git repository (URL or local path)")
    if not ref or ref.startswith("-") or any(c in ref for c in " ~^:?*[\\"):
        raise EnrollmentError(f"--ref {ref!r}: a branch or tag name")
    path = path.strip("/") or "."
    if path.startswith("/") or ".." in path.split("/"):
        raise EnrollmentError(f"--path {path!r}: relative to the repository root, without '..'")
    if lock not in ("repo", "managed"):
        raise EnrollmentError(f"--lock {lock!r}: repo or managed")
    if lock == "managed":
        raise EnrollmentError("--lock managed: the store-kept lock document comes with M6.5; use --lock repo")
    if credentials is not None and not re.match(r"^[a-z0-9-]+:", credentials):
        raise EnrollmentError(f"--source-credentials {credentials!r}: a secret ref (15), e.g. secret:aws-sm:/…")
    watch = list(watch) if watch else [("**" if path == "." else f"{path}/**")]
    return {
        "enrollment_version": ENROLLMENT_VERSION, "stack": stack,
        "source": {"git": git, "ref": ref, "path": path, "credentials": credentials},
        "lock": lock, "watch": watch,
        "floor": {"gate": floor_gate, "self_heal": floor_self_heal, "prune": floor_prune},
        "trust_domain": trust_domain, "enrolled_at": enrolled_at, "enrolled_by": enrolled_by,
    }


def read_enrollment(store: Any, stack: str) -> tuple[dict[str, Any], int] | None:
    try:
        doc, version = store.get_doc(enrollment_key(stack))
    except NotFound:
        return None
    if doc.get("enrollment_version") != ENROLLMENT_VERSION:
        raise EnrollmentError(f"enrollment of {stack}: version {doc.get('enrollment_version')!r}, this engine reads "
                              f"{ENROLLMENT_VERSION}")
    return doc, version


def write_enrollment(store: Any, record: Mapping[str, Any]) -> tuple[dict[str, Any] | None, int]:
    """Create or replace (compare-and-set on the version read): returns the
    previous record (None) and the new version."""
    key = enrollment_key(record["stack"])
    for _ in range(_DOC_ATTEMPTS):
        try:
            previous, version = store.get_doc(key)
        except NotFound:
            previous, version = None, None
        try:
            return previous, store.put_doc(key, dict(record), version)
        except Conflict:
            continue
    raise Conflict(f"{key}: too many concurrent writers")


def delete_records(store: Any, stack: str) -> bool:
    """``unenroll``: the enrollment and the status record. False if not enrolled."""
    found = False
    for key in (enrollment_key(stack), status_key(stack)):
        for _ in range(_DOC_ATTEMPTS):
            try:
                _, version = store.get_doc(key)
            except NotFound:
                break
            try:
                store.delete_doc(key, version)
                found = found or key == enrollment_key(stack)
                break
            except Conflict:
                continue
    return found


# --------------------------------------------------------------------------- status


def read_status(store: Any, stack: str) -> dict[str, Any] | None:
    try:
        return store.get_doc(status_key(stack))[0]
    except NotFound:
        return None


def empty_status(stack: str) -> dict[str, Any]:
    return {
        "status_version": STATUS_VERSION, "stack": stack, "sync": None, "health": "Unknown",
        "desired_revision": None, "applied_revision": None, "lock_hash": None, "last_iteration": None,
        "awaiting": [], "held": [], "fighting": [], "waiting_on": [],
        "failures": {"count": 0, "since": None, "next_attempt": None}, "next_resync": None,
    }


def update_status(store: Any, stack: str, change: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """Read-modify-write of the status record (compare-and-set, retried)."""
    key = status_key(stack)
    for _ in range(_DOC_ATTEMPTS):
        try:
            current, version = store.get_doc(key)
        except NotFound:
            current, version = empty_status(stack), None
        new = change({**empty_status(stack), **current})
        try:
            store.put_doc(key, new, version)
            return new
        except Conflict:
            continue
    raise Conflict(f"{key}: too many concurrent writers")


# --------------------------------------------------------------------------- [reconcile] of buldoz.toml


class ReconcileConfig:
    """``[reconcile]`` of the project's ``buldoz.toml`` at the reconciled
    revision (17 § Enrollment and configuration). M6.1 uses ``resync`` and
    ``full_resync``; the policy keys are checked, and a policy M6.1 cannot
    enforce yet (anything holding actions or plans back) is refused rather
    than ignored: an iteration then ends in ``Error`` and applies nothing."""

    DEFAULTS: dict[str, Any] = {
        "sync": "auto", "prune": True, "self_heal": True, "gate": None, "resync": "PT1H", "full_resync": "PT24H",
        "runner": "lambda", "deadline": "PT14M", "approval_ttl": "PT24H",
    }

    def __init__(self, table: Mapping[str, Any] | None):
        table = dict(table or {})
        known = set(self.DEFAULTS) | {"failure_budget", "fighting"}
        unknown = sorted(set(table) - known)
        if unknown:
            raise EnrollmentError(f"[reconcile]: unknown key(s) {', '.join(unknown)}")
        merged = {**self.DEFAULTS, **{k: v for k, v in table.items() if k in self.DEFAULTS}}
        if merged["sync"] not in ("auto", "manual"):
            raise EnrollmentError(f"[reconcile] sync = {merged['sync']!r}: auto or manual")
        if merged["runner"] not in ("lambda", "fargate", "codebuild"):
            raise EnrollmentError(f"[reconcile] runner = {merged['runner']!r}: lambda, fargate or codebuild")
        for name in ("prune", "self_heal"):
            if not isinstance(merged[name], bool):
                raise EnrollmentError(f"[reconcile] {name}: true or false")
        if merged["gate"] is not None and not isinstance(merged["gate"], str):
            raise EnrollmentError("[reconcile] gate: a CEL expression (string)")
        try:
            self.resync = parse_duration(merged["resync"])
            self.full_resync = parse_duration(merged["full_resync"])
            for name in ("deadline", "approval_ttl"):
                parse_duration(merged[name])
        except ValueError as exc:
            raise EnrollmentError(f"[reconcile]: {exc}") from None
        if self.resync <= 0 or self.full_resync <= 0:
            raise EnrollmentError("[reconcile] resync and full_resync are positive durations")
        self.values = merged
        self.table = table

    def unenforced(self, floor: Mapping[str, Any] | None) -> list[str]:
        """Policy settings that would hold something back, which M6.1 cannot
        do yet (holds, gate: M6.2): the iteration refuses to apply."""
        floor = floor or {}
        out = []
        if self.values["sync"] == "manual":
            out.append("sync = \"manual\"")
        for name in ("prune", "self_heal"):
            if self.values[name] is False or floor.get(name) is False:
                out.append(f"{name} = false")
        if self.values["gate"] or floor.get("gate"):
            out.append("gate")
        return out


def load_config(project: Any) -> ReconcileConfig:
    return ReconcileConfig((project.raw or {}).get("reconcile"))
