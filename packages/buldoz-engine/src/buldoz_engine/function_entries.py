"""Provider-function entries in registry bundles (20 § Function entry, 11 §
Build output).

A bundle may carry function entries next to its type entries: ``index.json``
maps each function ref (``aws::arn_parse``, ``buldoz::cidrsubnet@1``) to the
hash of ``functions/<hex>.json``, the entry stored as its JCS bytes. The root
hash (the hash of ``index.json``) covers them like it covers types. A key
whose namespace is followed by ``::`` is a function; every other key is a
type (one ``:`` after the namespace, even when the rest holds ``::``, as
``aws:AWS::S3::Bucket``): whoever lists a bundle's types leaves the function
refs out (``type_refs``).

``function_entry(bundle, ref)`` loads one entry on first use, as
``buldoz_core.registry.Bundle.entry`` loads a type: checked against its index
hash, validated against ``function-entry.schema.json`` (packaged copy, kept
identical by a test) and the schema's semantic rules (``function_rules``),
and its ``function`` must be its index key. Opening a bundle reads no
function entry: a bundle with functions opens in the time it takes to read
its index, as before.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from functools import cache
from importlib import resources
from typing import Any

from buldoz_core.diagnostics import Diagnostic
from buldoz_core.hashing import digest, digest_bytes
from buldoz_core.registry import Bundle, RegistryError
from buldoz_core.schema import Validator

__all__ = ["BUILTIN_NS", "FN_REF", "function_entry", "function_entry_schema", "function_refs", "function_rules",
           "function_validator", "is_function_ref", "type_refs"]

BUILTIN_NS = "buldoz"  # the engine's functions provider: its refs, and only its, carry @<v> (20, decided 12-21)
FN_REF = re.compile(r"^(?P<ns>[a-z][a-z0-9]{0,15})::(?P<name>[a-z][a-z0-9_]*)(?:@(?P<version>[0-9]+))?$")


def is_function_ref(key: str) -> bool:
    """A bundle index key that names a function (``<ns>::<name>``), not a type
    (``<ns>:<name>``: ``aws:AWS::S3::Bucket`` is a type)."""
    return key.partition(":")[2].startswith(":")


def type_refs(index: Iterable[str]) -> list[str]:
    """The type refs among a bundle's index keys, sorted (what ``Bundle.types()`` meant before functions)."""
    return sorted(k for k in index if not is_function_ref(k))


def function_refs(index: Iterable[str]) -> list[str]:
    """The function refs among a bundle's index keys, sorted."""
    return sorted(k for k in index if is_function_ref(k))


@cache
def function_entry_schema() -> dict[str, Any]:
    """Packaged copy of docs/specs/m0/function-entry.schema.json (kept identical by a test)."""
    text = resources.files("buldoz_engine").joinpath("schemas/function-entry.schema.json").read_text("utf-8")
    return json.loads(text)


@cache
def function_validator() -> Validator:
    return Validator(function_entry_schema())


def function_rules(entry: Mapping[str, Any], *, ns: str | None = None) -> list[tuple[str, str, tuple]]:
    """The semantic rules of function-entry.schema.json, on an entry that
    validates against the schema: ``[(rule, message, path)]``, rule one of
    ``function_signature`` (a variadic parameter that is not the last, two
    parameters with one name), ``function_version`` (``@<v>`` outside the
    built-in namespace, or a built-in without one) and ``namespace`` (the
    ref is not in ``ns``, when given)."""
    ref = entry["function"]
    out: list[tuple[str, str, tuple]] = []
    match = FN_REF.match(ref)
    if match is None:  # the schema's pattern: only reached when the caller skipped validation
        return [("function_signature", f"{ref!r} is not a function ref <ns>::<name>[@<v>]", (ref, "function"))]
    params = entry.get("params") or []
    for i, param in enumerate(params[:-1]):
        if param.get("variadic"):
            out.append(("function_signature", f"{ref}: parameter {param['name']!r} is variadic but not the last",
                        (ref, "params", i, "variadic")))
    seen: set[str] = set()
    for i, param in enumerate(params):
        if param["name"] in seen:
            out.append(("function_signature", f"{ref}: two parameters named {param['name']!r}",
                        (ref, "params", i, "name")))
        seen.add(param["name"])
    builtin = match["ns"] == BUILTIN_NS
    if builtin and match["version"] is None:
        out.append(("function_version", f"{ref}: a built-in function carries its version (<name>@<v>)",
                    (ref, "function")))
    elif not builtin and match["version"] is not None:
        out.append(("function_version", f"{ref}: only built-in ({BUILTIN_NS}::) functions carry a version; a "
                    "provider function is pinned by the provider binary or fingerprint", (ref, "function")))
    if ns is not None and match["ns"] != ns:
        out.append(("namespace", f"{ref} is not in namespace {ns!r}", (ref,)))
    return out


def function_entry(bundle: Bundle, ref: str) -> dict[str, Any]:
    """The compiled entry of function ``ref`` in ``bundle``, verified on first access."""
    cache_: dict[str, dict[str, Any]] = bundle.__dict__.setdefault("_functions", {})
    cached = cache_.get(ref)
    if cached is not None:
        return cached
    expected = bundle.index.get(ref) if is_function_ref(ref) else None
    if expected is None:
        raise RegistryError.one("registry.unknown_function", f"{ref!r} is not in registry {bundle.ns}@{bundle.version}")
    file = bundle.path / "functions" / f"{expected.split(':', 1)[1]}.json"
    try:
        if bundle.on_read:
            bundle.on_read(file)
        raw = file.read_bytes()
    except FileNotFoundError:
        raise RegistryError.one("registry.entry_missing", f"{file} is missing") from None
    try:
        entry = json.loads(raw)
    except ValueError as exc:
        raise RegistryError.one("registry.entry_hash_mismatch", f"{ref}: {file} is not JSON ({exc})") from None
    if digest_bytes(raw) != expected and digest(entry) != expected:  # stored as JCS: the bytes' hash suffices
        raise RegistryError.one("registry.entry_hash_mismatch", f"{ref}: entry hash {digest(entry)} != index {expected}")
    errors = sorted(function_validator().iter_errors(entry), key=lambda e: [str(p) for p in e.absolute_path])
    if errors:
        raise RegistryError([Diagnostic("registry.entry_invalid", f"{ref}: {e.message}", tuple(e.absolute_path))
                             for e in errors])
    if entry["function"] != ref:
        raise RegistryError.one("registry.entry_type_mismatch",
                                f"index key {ref!r} but entry function {entry['function']!r}")
    broken = function_rules(entry, ns=bundle.ns)
    if broken:
        raise RegistryError([Diagnostic("registry.entry_invalid", message, path) for _, message, path in broken])
    cache_[ref] = entry
    return entry
