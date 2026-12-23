"""Sensitive values at any depth (15 § Storage classes; ◆ review of 12-18,
DX audit E1).

A secret is not always a whole property: a Lambda function's
``Environment.Variables.DB_PASSWORD``, a container's ``Command[1]``. Every
rule of 15 holds at the full path of the value — map keys and list indexes
— not only at the top level:

- a value sent as an HMAC (a secret, a sensitive literal, a value derived
  from one) is persisted, and compared, as the HMAC of what comes back
  (*echoed*), wherever it sits (``mask_echoes``);
- a path the provider or the registry marks sensitive is persisted as its
  HMAC (``scrub``), or encrypted when it is a generated secret (executor);
- generated secrets (``enc``) a later read does not return are carried over
  at their path (``carry_enc``).

Paths are tuples of map keys (str) and list indexes (int); registry paths
may hold ``"*"`` for every element of a list (``expand``).
"""

from __future__ import annotations

import copy
from collections.abc import Iterator, Mapping
from typing import Any

__all__ = [
    "MISSING",
    "carry_enc",
    "expand",
    "keep_sealed",
    "get_at",
    "is_marker",
    "marker_paths",
    "mask_echoes",
    "registry_covers",
    "registry_sensitive",
    "remove_at",
    "scrub",
    "set_at",
    "strip_paths",
    "unseal_view",
]

Path = tuple[Any, ...]
MISSING: Any = object()


def is_marker(value: Any, tags: tuple[str, ...] = ("hmac", "enc")) -> bool:
    return isinstance(value, Mapping) and value.get("$t") in tags


def marker_paths(value: Any, tags: tuple[str, ...] = ("hmac", "enc"), prefix: Path = ()) -> list[Path]:
    """The path of every ``hmac``/``enc`` marker in ``value``, at any depth
    (the value itself: ``()``). Other tagged values (``unknown``, ``interp``,
    ``cel``) are not walked: they are not stored values."""
    if isinstance(value, Mapping):
        if "$t" in value:
            return [prefix] if value.get("$t") in tags else []
        return [p for k, v in value.items() for p in marker_paths(v, tags, prefix + (k,))]
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in marker_paths(v, tags, prefix + (i,))]
    return []


def get_at(value: Any, path: Path) -> Any:
    """The value at ``path``, or ``MISSING``. Never walks into a tagged value."""
    for step in path:
        if isinstance(value, Mapping) and "$t" not in value and not isinstance(step, int) and step in value:
            value = value[step]
        elif isinstance(value, list) and isinstance(step, int) and not isinstance(step, bool) \
                and 0 <= step < len(value):
            value = value[step]
        else:
            return MISSING
    return value


def set_at(value: Any, path: Path, new: Any, *, create: bool = False) -> bool:
    """Set the value at ``path`` in place (``path`` non-empty). With
    ``create``, missing map parents are created. False when the parent is
    not there."""
    holder = value
    for step in path[:-1]:
        nxt = get_at(holder, (step,))
        if nxt is MISSING:
            if not (create and isinstance(holder, dict) and "$t" not in holder and isinstance(step, str)):
                return False
            holder[step] = nxt = {}
        holder = nxt
    last = path[-1]
    if isinstance(holder, dict) and "$t" not in holder and isinstance(last, str):
        holder[last] = new
        return True
    if isinstance(holder, list) and isinstance(last, int) and 0 <= last < len(holder):
        holder[last] = new
        return True
    return False


def remove_at(value: Any, path: Path) -> None:
    """Remove the value at ``path`` in place: a map key is dropped, a list
    element becomes null (the other elements keep their indexes)."""
    holder = get_at(value, path[:-1])
    last = path[-1]
    if isinstance(holder, dict) and "$t" not in holder and last in holder:
        del holder[last]
    elif isinstance(holder, list) and isinstance(last, int) and 0 <= last < len(holder):
        holder[last] = None


def expand(pattern: Path | list[Any], value: Any, prefix: Path = ()) -> Iterator[Path]:
    """The concrete paths of ``value`` that ``pattern`` names (``"*"``:
    every element of a list), the ones present only."""
    if not pattern:
        yield prefix
        return
    step, rest = pattern[0], tuple(pattern[1:])
    if step == "*":
        if isinstance(value, list):
            for i, item in enumerate(value):
                yield from expand(rest, item, prefix + (i,))
        return
    sub = get_at(value, (step,))
    if sub is not MISSING:
        yield from expand(rest, sub, prefix + (step,))


def registry_sensitive(entry: Mapping[str, Any]) -> list[Path]:
    """The paths the registry marks ``sensitive`` (``properties`` keys are
    JSON Pointers, ``"*"`` for every list element), at any depth."""
    out = []
    for pointer, meta in (entry.get("properties") or {}).items():
        if (meta or {}).get("sensitive") and pointer.startswith("/"):
            out.append(tuple(s.replace("~1", "/").replace("~0", "~") for s in pointer[1:].split("/")))
    return out


def registry_covers(entry: Mapping[str, Any], path: Path | list[Any]) -> bool:
    """Whether the attribute at ``path`` is, or holds, a value the registry
    marks ``sensitive`` (a ref to ``Auth`` holds ``/Auth/Token``)."""
    path = tuple(path)
    for pattern in registry_sensitive(entry):
        if all(p == "*" and isinstance(q, int) or p == q for p, q in zip(pattern, path, strict=False)):
            return True
    return False


def _no_key(hmac_key: Any) -> bool:
    return hmac_key is None or hmac_key[0] == "none"


def _withhold(out: Any, path: Path, previous: Mapping[str, Any] | None) -> None:
    """No HMAC key (``--no-secrets``): the stored HMAC, never the plaintext."""
    held = get_at(previous or {}, path)
    if is_marker(held, ("hmac",)):
        set_at(out, path, copy.deepcopy(held))
    elif len(path) == 1:
        out.pop(path[0], None)
    else:
        remove_at(out, path)


def scrub(props: Mapping[str, Any], paths: list[Path] | list[list[Any]], hmac_key: tuple[str, bytes] | None,
          previous: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """``props`` with the value at each of ``paths`` (provider or registry
    marks; ``"*"`` allowed) replaced by its HMAC, at its full path. Without
    an HMAC key, the HMAC ``previous`` (the stored observation) holds there,
    else the value is dropped."""
    from .knowledge import hmac_value

    concrete = sorted({p for pattern in paths if pattern for p in expand(tuple(pattern), props)}, key=len)
    if not concrete:
        return dict(props)
    out = copy.deepcopy(dict(props))
    for path in concrete:
        value = get_at(out, path)  # MISSING below a path already hashed
        if value is MISSING or value is None or is_marker(value):
            continue
        if _no_key(hmac_key):
            _withhold(out, path, previous)
        else:
            set_at(out, path, hmac_value(*hmac_key, value))
    return out


def mask_echoes(observed: Mapping[str, Any], applied: Mapping[str, Any] | None,
                hmac_key: tuple[str, bytes] | None, previous: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """15 § Storage classes, *echoed*: a value the engine sent as a sensitive
    value (its applied input is an HMAC: a secret, or a value derived from
    one) is persisted — and compared — as the HMAC of what came back, never
    in plaintext, whatever the registry says of it, **at any depth** (◆ DX
    audit E1: ``Environment.Variables.DB_PASSWORD``).

    In a list that holds sent HMACs, an element whose HMAC equals one of them
    is masked too, wherever it is: a provider that reorders the list (a set)
    must not leave the secret in clear at another index."""
    from .knowledge import hmac_value

    sent_paths = marker_paths(applied or {}, ("hmac",))
    if not sent_paths:
        return dict(observed)
    out = copy.deepcopy(dict(observed))
    lists: dict[Path, dict[str, Mapping[str, Any]]] = {}
    for path in sent_paths:
        sent = get_at(applied, path)
        if len(path) > 1 and isinstance(path[-1], int) and sent.get("v"):
            lists.setdefault(path[:-1], {})[sent["v"]] = sent
        value = get_at(out, path)
        if value is MISSING or value is None or is_marker(value):
            continue
        if _no_key(hmac_key):
            # the echo cannot be judged: keep the stored HMAC, never the plaintext
            _withhold(out, path, previous)
            continue
        set_at(out, path, hmac_value(*hmac_key, value, sent.get("ref")))
    if _no_key(hmac_key):
        return out
    for parent, by_v in lists.items():
        items, sent_items = get_at(out, parent), get_at(applied, parent)
        if not isinstance(items, list):
            continue
        for i, item in enumerate(items):
            if item is None or is_marker(item):
                continue
            if isinstance(sent_items, list) and i < len(sent_items) and sent_items[i] == item:
                continue  # sent in clear at this index: not a secret
            masked = hmac_value(*hmac_key, item)
            if masked["v"] in by_v:
                ref = by_v[masked["v"]].get("ref")
                items[i] = hmac_value(*hmac_key, item, ref) if ref else masked
    return out


def carry_enc(observed: Mapping[str, Any], previous: Mapping[str, Any] | None) -> dict[str, Any]:
    """15: generated secrets are returned once — ``observed`` with every
    encrypted field of ``previous`` it lacks carried over, at its path."""
    from .crypto import enc_fields

    fields = [(p, f) for p, f in enc_fields(previous or {}) if p]
    missing = [(p, f) for p, f in fields if get_at(observed, p) is MISSING]
    if not missing:
        return dict(observed)
    out = copy.deepcopy(dict(observed))
    for path, field in missing:
        set_at(out, path, copy.deepcopy(field), create=True)
    return out


def keep_sealed(observed: Mapping[str, Any], previous: Mapping[str, Any] | None,
                hmac_key: tuple[str, bytes] | None) -> dict[str, Any]:
    """A value the row holds sealed (an ``enc`` field: a generated secret, or
    an output the program or the provider marks, 15 § Sensitivity) that a read
    returns in clear is never stored in clear: the same value (its HMAC equals
    the field's) keeps the field; another one becomes its HMAC (19 PP4 open
    question 4, decided 12-23)."""
    from .crypto import enc_fields
    from .knowledge import hmac_value

    fields = [(p, f) for p, f in enc_fields(previous or {}) if p]
    found = [(p, f, v) for p, f in fields
             if (v := get_at(observed, p)) is not MISSING and v is not None and not is_marker(v)]
    if not found:
        return dict(observed)
    out = copy.deepcopy(dict(observed))
    for path, field, value in found:
        if _no_key(hmac_key):
            set_at(out, path, copy.deepcopy(field))
            continue
        masked = hmac_value(*hmac_key, value)
        same = field.get("hk") == masked["k"] and field.get("h") == masked["v"]
        set_at(out, path, copy.deepcopy(field) if same else masked)
    return out


def strip_paths(value: Mapping[str, Any], paths: list[Path]) -> dict[str, Any]:
    """``value`` without what sits at ``paths`` (map keys dropped, list
    elements nulled)."""
    if not paths:
        return dict(value)
    out = copy.deepcopy(dict(value))
    for path in sorted(paths, key=len, reverse=True):
        if len(path) == 1:
            out.pop(path[0], None)
        else:
            remove_at(out, path)
    return out


def unseal_view(value: Any) -> Any:
    """Every marker in ``value`` reduced to what diffs compare: its HMAC
    (``{"k": "hmac", "v": …}``; an ``enc`` field by its ``h``: diffs never
    decrypt). Key ids, refs and origins are not compared."""
    if isinstance(value, Mapping):
        if value.get("$t") == "hmac":
            return {"k": "hmac", "v": value.get("v")}
        if value.get("$t") == "enc":
            return {"k": "hmac", "v": value.get("h")}
        if "$t" in value:
            return value
        return {k: unseal_view(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unseal_view(v) for v in value]
    return value
