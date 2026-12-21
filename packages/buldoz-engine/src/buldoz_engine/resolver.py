"""How the synth host answers questions about the outside world.

Every lookup-like synth request (06 § Methods) goes through a ``Resolver``.
Tests plug in ``StaticResolver``; the engine steps will plug in providers
(data sources, inventory), the state store (``stack_read``) and the planner
(``known``).
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

__all__ = ["DEFAULT_IDENTITY_CONFIG", "Resolved", "ResolveFailed", "Resolver", "StaticResolver"]

# identity_config per backend kind until providers' Describe supplies it (05 § describe).
DEFAULT_IDENTITY_CONFIG: dict[str, list[str]] = {
    "aws": ["partition", "account", "region"],
    "fake": ["partition", "account", "region"],
}


class ResolveFailed(Exception):
    """Resolution error (06: ``LookupFailed``); ``raw`` carries the provider error."""

    def __init__(self, message: str, raw: Any = None):
        super().__init__(message)
        self.raw = raw


@dataclass(frozen=True)
class Resolved:
    value: Any
    sensitive: bool = False


class Resolver(Protocol):
    def identity_config(self, kind: str) -> list[str]: ...
    def lookup(self, kind: str, backend: Mapping[str, Any], args: Any) -> Resolved: ...
    def inventory(self, backend: Mapping[str, Any], type_ref: str, filter: Any) -> Resolved: ...
    def secret_exists(self, ref: str) -> bool: ...
    def stack_read(self, params: Mapping[str, Any]) -> dict[str, Any]: ...
    def known(self, params: Mapping[str, Any]) -> dict[str, Any]: ...
    def call_function(self, ref: str, args: list[Any]) -> Resolved:
        """A function result a program inspects at synth (20 § Synth-time
        results): the pinned ``ref`` over plain ``args``."""
        ...
    def datasource_env(self) -> dict[str, str]:
        """Extra environment for the data-source worker (resolve-phase credentials, 10)."""
        ...


@dataclass
class StaticResolver:
    """Answers from data, for tests (language-neutral: plain JSON).

    ``answers`` = {
      "lookup":     [{"kind", "args", "value", "sensitive"?}],   # matched on kind + args
      "inventory":  [{"type", "filter", "value"}],
      "secrets":    ["ssm:/…", …],                               # refs that exist
      "stack_read": [{"params", "result"}],
      "known":      [{"params", "result"}],
      "function":   [{"fn", "args", "value"} | {"fn", "args", "error"}],  # matched on fn + args
    }
    A function call with no answer is evaluated: built-ins (``buldoz::``) in
    the engine (``functions.Functions``), provider functions refused (no
    provider here).
    ``calls`` records every resolution (tests assert "no resolver call")."""

    answers: dict[str, Any] = field(default_factory=dict)
    calls: list[tuple[str, Any]] = field(default_factory=list)

    def identity_config(self, kind: str) -> list[str]:
        return DEFAULT_IDENTITY_CONFIG.get(kind, [])

    def _match(self, section: str, **want: Any) -> dict[str, Any]:
        for item in self.answers.get(section, []):
            if all(item.get(k) == v for k, v in want.items()):
                return item
        raise ResolveFailed(f"no {section} answer for {want}", raw={"section": section, "query": want})

    def lookup(self, kind: str, backend: Mapping[str, Any], args: Any) -> Resolved:
        self.calls.append(("lookup", {"kind": kind, "args": args}))
        item = self._match("lookup", kind=kind, args=args)
        return Resolved(copy.deepcopy(item["value"]), bool(item.get("sensitive")))

    def inventory(self, backend: Mapping[str, Any], type_ref: str, filter: Any) -> Resolved:
        self.calls.append(("inventory", {"type": type_ref, "filter": filter}))
        item = self._match("inventory", type=type_ref, filter=filter)
        return Resolved(copy.deepcopy(item["value"]))

    def secret_exists(self, ref: str) -> bool:
        self.calls.append(("secret", ref))
        return ref in self.answers.get("secrets", [])

    def stack_read(self, params: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append(("stack_read", dict(params)))
        return copy.deepcopy(self._match("stack_read", params=dict(params))["result"])

    def known(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Matched on ``address`` and ``path`` only (the ``node`` payload is the
        program's own IR node); no matching answer → ``{"unknown": …}``, as a
        real engine answers for values it cannot know before apply."""
        self.calls.append(("known", dict(params)))
        address = params.get("address") or (params.get("node") or {}).get("address")
        for item in self.answers.get("known", []):
            want = item.get("params", {})
            if want.get("address") == address and list(want.get("path", [])) == list(params.get("path", [])):
                return copy.deepcopy(item["result"])
        return {"unknown": "no known answer in StaticResolver"}

    def call_function(self, ref: str, args: list[Any]) -> Resolved:
        self.calls.append(("function", {"fn": ref, "args": args}))
        for item in self.answers.get("function", []):
            if item.get("fn") == ref and item.get("args") == args:
                if "error" in item:
                    raise ResolveFailed(f"{ref}: {item['error']}")
                return Resolved(copy.deepcopy(item["value"]))
        from .functions import FunctionFailed, Functions

        try:
            return Resolved(Functions().call(ref, list(args)))
        except FunctionFailed as exc:
            raise ResolveFailed(f"{ref}: {exc}") from None

    def datasource_env(self) -> dict[str, str]:
        return {}
