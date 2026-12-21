"""Three-way diff of one resource (03 § Three-way diff, 09 § What is drift).

``D`` desired (plan values from ``Knowledge``), ``A`` applied (``applied_inputs``
of the row, as sent), ``O`` observed (as received). Every side is normalized
at diff time with the registry metadata (11 § Normalization), then compared
per leaf path. Leaves are scalars and lists; maps (including tags, compared
per key so foreign tags are left alone) are walked.

=========================  =====================  ===============================
case                       class                  effect
=========================  =====================  ===============================
D = A = O                  —                      in sync
D ≠ A, A = O               config                 update
D = A, O ≠ A               drift                  revert
D ≠ A, A ≠ O, D = O        —                      record (converged outside)
D ≠ A, A ≠ O, D ≠ O        drift                  update (desired wins), drift reported
D = ·, A = ·, O ≠ ·        —                      owned by others: ignored
D = ·, A ≠ ·               reset                  reset to default, or by the step's reset
                                                  call; else stop managing
ignore_changes             —                      ignored
A unknown (after rebuild)  unverified             update, not drift
sensitive / write-only     config                 compared as HMAC(D) vs A; O never read
=========================  =====================  ===============================

Sensitivity holds at any depth (◆ review of 12-18, DX audit E1): a path
below a top-level property is sensitive when D or A holds an ``hmac``/``enc``
marker there (``Environment.Variables.DB_PASSWORD`` set from a secret,
``Command[1]``) or the registry marks it ``sensitive``. D is compared as its
HMAC there, and O is never read there: A's value stands in for it, as at the
top level, so an echoed secret is neither a perpetual drift nor a plaintext
in the plan.

A change on a create-only path (or a ``replace_on_paths`` path, or drift on
a create-only path) makes the action a replace. An unknown ``D`` value
counts as a change; on a create-only path it is a certain replace when the
unknown certainly differs (a new object's id), else it raises the envelope
to ``replace`` (08 § Unknowns).
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from buldoz_core import canonicalize

from .knowledge import Knowledge, certainty, contains_unknown, first_unknown, hmac_value
from .normalize import nested_defaults, normalize_property
from .sensitive import (
    MISSING,
    expand,
    get_at,
    is_marker,
    marker_paths,
    registry_sensitive,
    set_at,
    unseal_view,
)

__all__ = ["NodeDiff", "diff_node", "tags_to_map", "tags_from_map"]

Path = tuple[str | int, ...]
_MISSING = object()


@dataclass
class NodeDiff:
    entries: list[dict[str, Any]] = field(default_factory=list)
    changed_props: set[str] = field(default_factory=set)  # top-level props an update sends
    replace_reasons: list[str] = field(default_factory=list)
    uncertain_replace: list[dict[str, Any]] = field(default_factory=list)
    record: list[Path] = field(default_factory=list)  # converged outside
    stop_managing: list[Path] = field(default_factory=list)
    unknown_paths: list[tuple[Path, dict[str, Any]]] = field(default_factory=list)
    desired_change: bool = False  # some path where D differs from A (an update sends it)
    # paths the engine sees changing that a plain provider's plan leaves as
    # they are (tf-aws step 5): not in ``entries``, written as applied
    provider_same: list[Path] = field(default_factory=list)

    @property
    def drift(self) -> bool:
        return any(e["class"] == "drift" for e in self.entries)

    @property
    def config(self) -> bool:
        return self.desired_change or any(e["class"] in ("config", "reset", "unverified") for e in self.entries)

    @property
    def replace(self) -> bool:
        return bool(self.replace_reasons)


def tags_to_map(value: Any, fmt: str | None) -> Any:
    if value is _MISSING or value is None:
        return value
    if fmt == "list_kv" and isinstance(value, list):
        return {t["Key"]: t.get("Value") for t in value if isinstance(t, Mapping) and "Key" in t}
    return value


def tags_from_map(value: Any, fmt: str | None) -> Any:
    if fmt == "list_kv" and isinstance(value, Mapping) and value.get("$t") is None:
        return [{"Key": k, "Value": value[k]} for k in sorted(value)]
    return value


def _same(a: Any, b: Any) -> bool:
    if a is _MISSING or b is _MISSING:
        return a is b
    return canonicalize(a) == canonicalize(b)


def _leaves(value: Any, prefix: Path, into: dict[Path, Any]) -> None:
    if isinstance(value, Mapping) and value.get("$t") is None and value:
        for key, sub in value.items():
            _leaves(sub, prefix + (key,), into)
    else:
        into[prefix] = value


def _reset_props(entry: Mapping[str, Any]) -> set[str]:
    """Top-level properties covered by a composite step that declares a
    ``reset`` call (02 § Composites)."""
    return {c[0] if isinstance(c, list) else str(c).strip("/").split("/")[0]
            for step in (entry.get("composite") or {}).get("steps") or [] if step.get("reset")
            for c in step.get("covers") or []}


def _covered(path: Path, paths: list[list[Any]]) -> bool:
    return any(tuple(p) == path[: len(p)] for p in paths)


def diff_node(
    *,
    address: str,
    desired: Mapping[str, Any],
    applied: Mapping[str, Any] | None,
    observed: Mapping[str, Any] | None,
    entry: Mapping[str, Any],
    lifecycle: Mapping[str, Any],
    ctx: Mapping[str, Any],
    knowledge: Knowledge,
    applied_unknown: bool = False,
) -> NodeDiff:
    out = NodeDiff()
    meta_of = entry.get("properties", {})
    tag_prop = (entry.get("ownership") or {}).get("tag_property") or [None]
    tag_prop = tag_prop[0] if tag_prop else None
    tag_fmt = (entry.get("ownership") or {}).get("tag_format")
    read_only = {p[0] for p in entry.get("read_only") or []}
    write_only = {p[0] for p in entry.get("write_only") or []}
    sensitive = {k[1:] for k, m in meta_of.items() if m.get("sensitive")} | write_only
    # 15 § Sensitivity: a property sent as an HMAC (a secret, or derived from
    # one) is compared as one; its observed (echoed) copy is never compared.
    for side in (desired, applied):
        for prop, value in (side or {}).items():
            if isinstance(value, Mapping) and value.get("$t") in ("hmac", "enc"):
                sensitive.add(prop)
    create_only = [list(p) for p in entry.get("create_only") or []]
    replace_paths = [list(p) for p in lifecycle.get("replace_on_paths") or []]
    ignore = lifecycle.get("ignore_changes") or []
    if ignore == "all":
        return out
    ignored = [list(p) for p in ignore]
    # ◆ DX audit E1: sensitive paths below the top level — markers on D or A
    # (a secret in a map or a list), registry marks — by top-level property
    nested: dict[str, set[Path]] = {}
    for side in (desired, applied):
        for path in marker_paths(side or {}):
            if len(path) > 1 and path[0] not in sensitive:
                nested.setdefault(path[0], set()).add(path[1:])
    for pattern in registry_sensitive(entry):
        if len(pattern) > 1 and pattern[0] not in sensitive:
            for side in (desired, applied, observed):
                for path in expand(pattern, side or {}):
                    nested.setdefault(path[0], set()).add(path[1:])

    def hashed(value: Any, prop: str, sub: Path) -> Any:
        """D's plaintext at a sensitive path: its HMAC (15), never decrypted."""
        if isinstance(value, Mapping) and value.get("$t") == "enc":
            return {"$t": "hmac", "k": value["hk"], "v": value["h"]}
        if contains_unknown(value) or is_marker(value, ("hmac",)):
            return value
        if knowledge.hmac_key is None:
            # 15 § Plan without secrets: the apply hashes the literal and narrows
            return {"$t": "unknown", "from": {"address": address, "path": [prop, *sub]}, "literal": True}
        hasher = getattr(knowledge, "_hash_plain", None)
        return hasher(value) if hasher else hmac_value(*knowledge.hmac_key, value)

    def nested_view(prop: str, value: Any, which: str) -> Any:
        """``value`` with its nested sensitive paths as the diff compares
        them: D hashed, O replaced by A (O is never read there)."""
        paths = nested.get(prop)
        if not paths or not isinstance(value, (Mapping, list)):
            return value
        value = copy.deepcopy(value)
        for sub in sorted(paths, key=len):
            here = get_at(value, sub)
            if here is MISSING:
                continue
            if which == "O":
                sent = get_at((applied or {}).get(prop, MISSING), sub) if applied else MISSING
                if sent is not MISSING:
                    set_at(value, sub, copy.deepcopy(sent))
            elif which == "D" and here is not None:
                set_at(value, sub, hashed(here, prop, sub))
        return value

    def view(side: Mapping[str, Any] | None, which: str) -> dict[Path, Any]:
        leaves: dict[Path, Any] = {}
        if side is None:
            return leaves
        for prop, value in side.items():
            if prop in read_only and which != "D":
                continue
            meta = meta_of.get(f"/{prop}", {})
            if prop in sensitive:
                if which == "O":
                    continue
                if isinstance(value, Mapping) and value.get("$t") == "enc":
                    value = {"$t": "hmac", "k": value["hk"], "v": value["h"]}  # 15: diffs never decrypt
                if which == "D" and not contains_unknown(value) and not (
                    isinstance(value, Mapping) and value.get("$t") == "hmac"
                ):
                    if knowledge.hmac_key is None:
                        # 15 § Plan without secrets: no HMAC key → the path is
                        # unknown, the apply hashes the literal and narrows.
                        value = {"$t": "unknown", "from": {"address": address, "path": [prop]}, "literal": True}
                    else:
                        hasher = getattr(knowledge, "_hash_plain", None)
                        value = hasher(value) if hasher else hmac_value(*knowledge.hmac_key, value)
                if which == "A" and knowledge.hmac_key is None and isinstance(value, Mapping) \
                        and value.get("$t") == "hmac":
                    leaves[(prop,)] = {"k": "hmac", "v": value.get("v")}
                    continue
                leaves[(prop,)] = {"k": "hmac", "v": value.get("v")} if isinstance(value, Mapping) and value.get("$t") == "hmac" else value
                continue
            value = nested_view(prop, value, which)
            start = len(leaves)
            if prop == tag_prop:
                _leaves(tags_to_map(value, tag_fmt) or {}, (prop,), leaves)
            else:
                if not contains_unknown(value):
                    value = normalize_property(nested_defaults(prop, value, meta_of), meta, ctx)
                _leaves(value, (prop,), leaves)
            if prop in nested:  # markers compared by their HMAC only (key ids, refs: not compared)
                for path in list(leaves)[start:]:
                    leaves[path] = unseal_view(leaves[path])
        return leaves

    D = view(desired, "D")
    A = None if applied_unknown else view(applied, "A")
    OBS = view(observed, "O") if observed is not None else None

    def default_for(path: Path) -> Any:
        if len(path) != 1:
            return _MISSING
        meta = meta_of.get(f"/{path[0]}", {})
        return meta["default"] if "default" in meta else _MISSING

    paths = set(D) | set(A or {}) | set(OBS or {})
    for path in sorted(paths, key=lambda p: [str(x) for x in p]):
        if _covered(path, ignored):
            continue
        d = D.get(path, _MISSING)
        a = (A or {}).get(path, _MISSING)
        o = (OBS or {}).get(path, _MISSING) if OBS is not None else a  # not observed: assume as applied
        dflt = default_for(path)
        if dflt is not _MISSING:
            d_eff = dflt if d is _MISSING else d
            a_eff = dflt if a is _MISSING else a
            o_eff = dflt if o is _MISSING else o
        else:
            d_eff, a_eff, o_eff = d, a, o
        top = path[0]
        is_sensitive = top in sensitive
        removed = d is _MISSING and a is not _MISSING

        if A is None:  # applied unknown: two-way, "unverified"
            if d is _MISSING:
                continue
            if contains_unknown(d) or not _same(d_eff, o_eff):
                _change(out, path, "unverified", before=o, after=d, knowledge=knowledge,
                        create_only=create_only, replace_paths=replace_paths, address=address)
            continue

        if d is _MISSING and a is _MISSING:
            continue  # owned by others (or nobody)
        if contains_unknown(d):
            _change(out, path, "config", before=a, after=d, knowledge=knowledge,
                    create_only=create_only, replace_paths=replace_paths, address=address)
            continue
        d_vs_a = _same(d_eff, a_eff)
        a_vs_o = True if is_sensitive else _same(a_eff, o_eff)
        if d_vs_a and a_vs_o:
            continue
        if d_vs_a and not a_vs_o:
            _change(out, path, "drift", before=a, after=d, observed=o, knowledge=knowledge,
                    create_only=create_only, replace_paths=replace_paths, address=address, drift=True)
            continue
        if not d_vs_a and not a_vs_o and _same(d_eff, o_eff):
            out.record.append(path)
            continue
        if removed:
            if dflt is not _MISSING:
                _change(out, path, "reset", before=a, after=dflt, knowledge=knowledge,
                        create_only=create_only, replace_paths=replace_paths, address=address)
            elif top not in desired and top in _reset_props(entry):
                # 02 § Composites: a property removed from the program whose step
                # declares a reset (DeleteBucketLifecycle) — it was ours, the step
                # runs without it and the provider calls the reset
                out.desired_change = True
                _change(out, path, "reset", before=a, after=_MISSING, knowledge=knowledge,
                        create_only=create_only, replace_paths=replace_paths, address=address)
            elif len(path) > 1 and top in desired:
                # a key removed from a map the program still sends (an owned tag,
                # an environment variable): the update sends the map without it,
                # which removes it (03: owned tags removed from the program are
                # removed; only keys Buldoz never wrote are left alone)
                out.desired_change = True
                _change(out, path, "reset", before=a, after=_MISSING, knowledge=knowledge,
                        create_only=create_only, replace_paths=replace_paths, address=address)
            else:
                out.stop_managing.append(path)
            continue
        cls = "drift" if not a_vs_o else "config"
        out.desired_change = True
        _change(out, path, cls, before=a, after=d, observed=o if cls == "drift" else _MISSING,
                knowledge=knowledge, create_only=create_only, replace_paths=replace_paths,
                address=address, drift=cls == "drift")
    return out


def _plain(value: Any) -> Any:
    if value is _MISSING:
        return _MISSING
    if isinstance(value, Mapping) and value.get("k") == "hmac" and set(value) == {"k", "v"}:
        return {"$t": "hmac", "k": "plan", "v": value["v"]}
    if isinstance(value, list):  # a list holding sensitive elements (◆ DX audit E1)
        return [_plain(v) for v in value]
    return value


def _change(
    out: NodeDiff,
    path: Path,
    cls: str,
    *,
    before: Any,
    after: Any,
    knowledge: Knowledge,
    create_only: list[list[Any]],
    replace_paths: list[list[Any]],
    address: str,
    observed: Any = _MISSING,
    drift: bool = False,
) -> None:
    entry: dict[str, Any] = {"path": list(path), "class": cls}
    for key, value in (("before", before), ("after", after), ("observed", observed)):
        value = _plain(value)
        if value is not _MISSING:
            entry[key] = value
    out.entries.append(entry)
    out.changed_props.add(str(path[0]))
    replace_trigger = _covered(path, create_only) or _covered(path, replace_paths)
    unk = first_unknown(after)
    if unk:
        out.unknown_paths.append((path, unk))
    if not replace_trigger:
        return
    if unk:
        unk, certain = certainty(knowledge, after)  # a function result over it may keep its value (20)
        src = unk["from"]
        if certain:
            out.replace_reasons.append(f"{'/'.join(map(str, path))} depends on a value that changes ({src['address']})")
        else:
            out.uncertain_replace.append({"path": list(path), "from": src})
        return
    what = "drift on create-only" if drift else "create-only"
    out.replace_reasons.append(f"{what} property {'/'.join(map(str, path))} changed")
