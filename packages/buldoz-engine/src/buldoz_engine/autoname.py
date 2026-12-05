"""Autoname resolution at plan (docs/specs/m0/12-frontend.md § A5).

The front-end emits ``{"$t": "autoname", "prefix", "suffix_len"}`` with the
prefix already sanitized to the naming property's rules and short enough to
leave room for the separator, the suffix and any ``ending``. The engine
completes it deterministically:

    digest = sha256(JCS([store_id, stack, address, generation]))
    suffix = base32(digest), lowercase, no padding, first suffix_len chars
    name   = prefix + sep + suffix + ending

- ``generation`` is the row's integer (03 § resources), 0 for a new row;
  a replace uses ``generation + 1`` so the replacement gets a new name and
  create-before-destroy works.
- ``sep`` is ``-`` when the property's charset allows it, else nothing
  (the same rule as the front-end).
- ``suffix`` is uppercased when the property's ``case`` is ``upper``.
- ``ending`` (e.g. ``.fifo``) is appended when its CEL ``when`` holds over
  ``{props, partition, account, region}``.
- An existing row (or a move's source row) keeps its applied name: callers
  only resolve autonames for creates and replaces.

The split with the front-end is deliberate: the front-end only knows the
logical name, the engine alone knows the store id, the address's generation
and the final property values, so no code is shared.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Mapping
from typing import Any

from buldoz_core import canonicalize

from .cel import CelError, evaluate

__all__ = ["AutonameError", "resolve_autoname", "suffix"]


class AutonameError(ValueError):
    pass


def suffix(store_id: str, stack: str, address: str, generation: int, length: int) -> str:
    digest = hashlib.sha256(canonicalize([store_id, stack, address, generation])).digest()
    return base64.b32encode(digest).decode("ascii").rstrip("=").lower()[:length]


def resolve_autoname(
    value: Mapping[str, Any],
    spec: Mapping[str, Any],
    *,
    store_id: str,
    stack: str,
    address: str,
    generation: int,
    props: Mapping[str, Any] | None = None,
    ctx: Mapping[str, Any] | None = None,
) -> str:
    """The final name for an ``autoname`` IR value of a property with
    registry ``autoname`` metadata ``spec``."""
    if value.get("$t") != "autoname":
        raise AutonameError(f"not an autoname value: {value!r}")
    charset = re.compile(spec["charset"])
    sep = "-" if charset.fullmatch("-") else ""
    tail = suffix(store_id, stack, address, generation, int(value["suffix_len"]))
    if spec.get("case") == "upper":
        tail = tail.upper()
    name = f"{value['prefix']}{sep}{tail}"

    ending = spec.get("ending")
    if isinstance(ending, Mapping):
        when = ending.get("when")
        applies = True
        if isinstance(when, Mapping) and "cel" in when:
            env = {"props": dict(props or {}), **{k: (ctx or {}).get(k, "") for k in ("partition", "account", "region")}}
            try:
                applies = bool(evaluate(when["cel"], env))
            except CelError as exc:
                raise AutonameError(f"autoname ending condition: {exc}") from None
        if applies:
            name += ending["text"]

    if len(name) > int(spec["max_len"]):
        raise AutonameError(f"autoname {name!r} exceeds max_len {spec['max_len']}")
    body = name[: len(name) - len(ending["text"])] if isinstance(ending, Mapping) and name.endswith(ending["text"]) else name
    if not all(charset.fullmatch(c) for c in body):
        raise AutonameError(f"autoname {name!r} has characters outside {spec['charset']}")
    return name
