"""Trigger messages and their folding into one iteration (17 § Triggers,
§ Queue and coalescing).

A trigger only says "iterate this stack soon": what gets applied always
comes from a fresh synth and a fresh observation."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from buldoz_core import canonicalize

__all__ = ["KINDS", "Folded", "TriggerError", "dedup_id", "fold", "group_id", "make_trigger"]

TRIGGER_VERSION = 1
# Every kind of 17 § Triggers. M6.1 acts on all of them as "iterate now";
# `approved` (M6.2) and `resume` (M6.3) are accepted and reported as not
# acted on yet, `config`/`drift_hint` keys and pids are recorded (M6.5).
KINDS = ("source", "config", "stack_changed", "drift_hint", "resync", "full_resync", "approved", "resume",
         "settled", "manual")
# Order of the kinds in a folded trigger (and in the status' `trigger`).
_PRIORITY = {kind: i for i, kind in enumerate(
    ("approved", "resume", "source", "config", "stack_changed", "drift_hint", "full_resync", "resync", "settled",
     "manual"))}
NOT_YET = {"approved": "M6.2 (stored plans)", "resume": "M6.3 (yield and continuation)"}


class TriggerError(ValueError):
    """A trigger message that is not one (unknown kind, wrong field types)."""


def _strings(value: Any, what: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise TriggerError(f"trigger {what}: a list of strings")
    return list(value)


def make_trigger(data: Mapping[str, Any], *, store_id: str, stack: str | None, at: str) -> dict[str, Any]:
    """A complete trigger from a partial one (``bdz reconcile --trigger``):
    ``trigger_version``, ``store_id``, ``stack``, ``at``, ``keys``, ``pids``
    filled in; checked."""
    if not isinstance(data, Mapping):
        raise TriggerError("a trigger is a JSON object")
    kind = data.get("kind", "manual")
    if kind not in KINDS:
        raise TriggerError(f"trigger kind {kind!r}: one of {', '.join(KINDS)}")
    out: dict[str, Any] = {
        "trigger_version": data.get("trigger_version", TRIGGER_VERSION), "store_id": data.get("store_id", store_id),
        "stack": data.get("stack", stack), "kind": kind, "at": data.get("at", at),
        "keys": _strings(data.get("keys"), "keys"), "pids": _strings(data.get("pids"), "pids"),
    }
    for name in ("revision", "plan_hash", "run_id", "producer"):
        if data.get(name) is not None:
            if not isinstance(data[name], str):
                raise TriggerError(f"trigger {name}: a string")
            out[name] = data[name]
    if out["trigger_version"] != TRIGGER_VERSION:
        raise TriggerError(f"trigger_version {out['trigger_version']!r}: this engine reads {TRIGGER_VERSION}")
    if not isinstance(out["stack"], str) or not out["stack"]:
        raise TriggerError("a trigger names its stack")
    if out["store_id"] != store_id:
        raise TriggerError(f"trigger for store {out['store_id']}, this store is {store_id}")
    return out


def group_id(trigger: Mapping[str, Any]) -> str:
    """The FIFO group: one per stack of a store (``MessageGroupId``)."""
    return f"{trigger['store_id']}/{trigger['stack']}"


def dedup_id(trigger: Mapping[str, Any]) -> str:
    """``MessageDeduplicationId`` = sha256(JCS([stack, kind, revision, keys,
    pids, plan_hash, run_id])): identical triggers collapse whatever their
    ``at``."""
    parts = [trigger.get("stack"), trigger.get("kind"), trigger.get("revision"), sorted(trigger.get("keys") or []),
             sorted(trigger.get("pids") or []), trigger.get("plan_hash"), trigger.get("run_id")]
    return hashlib.sha256(canonicalize(parts)).hexdigest()


@dataclass
class Folded:
    """Several triggers handled as one iteration (17 § Queue and coalescing):
    the union of ``keys`` and ``pids``, the newest ``revision`` (messages of
    a group arrive in order: the last one carrying a revision),
    ``refresh = full`` if any is ``full_resync``."""

    stack: str
    kinds: list[str]
    revision: str | None = None
    keys: list[str] = field(default_factory=list)
    pids: list[str] = field(default_factory=list)
    refresh: str = "auto"
    count: int = 0
    not_acted: list[dict[str, Any]] = field(default_factory=list)  # approved/resume before M6.2/M6.3

    @property
    def label(self) -> str:
        """The status' ``last_iteration.trigger``: the kinds, comma-separated."""
        return ",".join(self.kinds)

    def to_record(self) -> dict[str, Any]:
        """``runs.trigger`` (17 § State additions)."""
        out: dict[str, Any] = {"kinds": list(self.kinds), "revision": self.revision, "keys": list(self.keys),
                               "pids": list(self.pids), "refresh": self.refresh, "messages": self.count}
        if self.not_acted:
            out["not_acted"] = list(self.not_acted)
        return out


def fold(triggers: Iterable[Mapping[str, Any]]) -> Folded:
    items = list(triggers)
    if not items:
        raise TriggerError("nothing to fold")
    stacks = {t["stack"] for t in items}
    if len(stacks) != 1:
        raise TriggerError(f"one iteration is one stack, got {', '.join(sorted(stacks))}")
    kinds = sorted({t["kind"] for t in items}, key=lambda k: _PRIORITY[k])
    folded = Folded(stack=items[0]["stack"], kinds=kinds, count=len(items))
    keys: set[str] = set()
    pids: set[str] = set()
    for trigger in items:
        if trigger.get("revision"):
            folded.revision = trigger["revision"]
        keys.update(trigger.get("keys") or [])
        pids.update(trigger.get("pids") or [])
        if trigger["kind"] == "full_resync":
            folded.refresh = "full"
        if trigger["kind"] in NOT_YET:
            folded.not_acted.append({"kind": trigger["kind"], "reason": f"not acted on before {NOT_YET[trigger['kind']]}",
                                     **{k: trigger[k] for k in ("plan_hash", "run_id") if k in trigger}})
    folded.keys, folded.pids = sorted(keys), sorted(pids)
    return folded
