"""Post-apply perpetual-diff check (11 § Finding missing normalizers, RG-07).

After every successful write the executor compares what it **sent**
(``applied_inputs``) with what the provider **returned** for those paths,
both normalized with the registry metadata (and the property default for a
returned value that is absent). Any difference is a *perpetual-diff
suspect*: the next plan would show a change nothing can converge, either
because a normalizer binding is missing (the value is equivalent but
spelled differently) or because the provider ignored part of the call. The
executor logs each suspect and lists them in the run summary; the M4
nightly on real AWS collects them to grow the normalizer catalog.

Never compared: read-only attributes (never sent), sensitive and
write-only properties (only HMACs are kept, plaintext is never logged),
values still holding a tagged object (unknown, secret, HMAC), and tags not
sent (owned by others).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from buldoz_core import canonicalize

from .diff import tags_to_map
from .normalize import NormalizerError, nested_defaults, normalize_property

__all__ = ["log_suspects", "perpetual_diff_suspects"]

log = logging.getLogger("buldoz.engine.suspects")

_MISSING = object()


def _tagged(value: Any) -> bool:
    if isinstance(value, Mapping):
        return "$t" in value or any(_tagged(v) for v in value.values())
    if isinstance(value, list):
        return any(_tagged(v) for v in value)
    return False


def _leaves(value: Any, prefix: tuple, into: dict[tuple, Any]) -> None:
    if isinstance(value, Mapping) and value:
        for key, sub in value.items():
            _leaves(sub, prefix + (key,), into)
    else:
        into[prefix] = value


def _same(a: Any, b: Any) -> bool:
    if a is _MISSING or b is _MISSING:
        return a is b
    return canonicalize(a) == canonicalize(b)


def perpetual_diff_suspects(*, address: str, type_name: str, entry: Mapping[str, Any], sent: Mapping[str, Any],
                            returned: Mapping[str, Any], ctx: Mapping[str, Any],
                            quiet: bool = False) -> list[dict[str, Any]]:
    """Suspects ``[{address, type, path, sent, returned}]`` (raw values of the
    property at fault; ``returned`` is null when the provider omitted it),
    logged unless ``quiet`` (the executor reads a lagging type again first)."""
    meta_of = entry.get("properties") or {}
    own = entry.get("ownership") or {}
    tag_prop = (own.get("tag_property") or [None])[0]
    tag_fmt = own.get("tag_format")
    read_only = {p[0] for p in entry.get("read_only") or [] if len(p) == 1}
    write_only = {p[0] for p in entry.get("write_only") or []}
    sensitive = {k[1:] for k, m in meta_of.items() if m.get("sensitive")} | write_only
    out: list[dict[str, Any]] = []

    def suspect(path: tuple, sent_value: Any, got: Any) -> None:
        out.append({"address": address, "type": type_name, "path": list(path), "sent": sent_value,
                    "returned": None if got is _MISSING else got})

    for prop, value in sent.items():
        if prop in read_only or prop in sensitive or _tagged(value):
            continue
        got = returned.get(prop, _MISSING)
        if prop == tag_prop:
            mine = tags_to_map(value, tag_fmt) or {}
            theirs = tags_to_map(got, tag_fmt) if got is not _MISSING else {}
            for key, tag_value in (mine.items() if isinstance(mine, Mapping) else ()):
                other = theirs.get(key, _MISSING) if isinstance(theirs, Mapping) else _MISSING
                if not _same(tag_value, other):
                    suspect((prop, key), tag_value, other)
            continue
        meta = meta_of.get(f"/{prop}", {})
        try:
            mine = normalize_property(nested_defaults(prop, value, meta_of), meta, ctx)
            if got is _MISSING:
                theirs = normalize_property(meta["default"], meta, ctx) if "default" in meta else _MISSING
            else:
                theirs = normalize_property(nested_defaults(prop, got, meta_of), meta, ctx)
        except NormalizerError as exc:  # a value the normalizer refuses: report, compare raw
            log.warning("%s %s: normalizer failed in the post-apply check: %s", address, prop, exc)
            mine, theirs = value, got
        if theirs is _MISSING:
            suspect((prop,), value, got)
            continue
        sent_leaves: dict[tuple, Any] = {}
        got_leaves: dict[tuple, Any] = {}
        _leaves(mine, (prop,), sent_leaves)
        _leaves(theirs, (prop,), got_leaves)
        if any(not _same(v, got_leaves.get(path, _MISSING)) for path, v in sent_leaves.items()):
            suspect((prop,), value, got)
    if not quiet:
        log_suspects(out)
    return out


def log_suspects(suspects: list[dict[str, Any]]) -> None:
    for item in suspects:
        log.warning("perpetual-diff suspect: %s %s %s sent %r, provider returned %r",
                    item["type"], item["address"], "/".join(map(str, item["path"])), item["sent"], item["returned"])
