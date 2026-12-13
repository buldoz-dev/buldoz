"""Components (12 § B5): ``ComponentResource`` and the ``group()`` sugar.

A component contributes one address segment (its name) to its children and
has no IR node of its own; its type is kept in each child's
``origin.components`` for display. ``ResourceOptions(providers=…)`` on a
component (or ``provider=``) applies to its children, recursively, unless a
child names its own provider.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping
from typing import Any

from ._program import BuldozError, program
from .options import ResourceOptions
from .origin import node_origin

__all__ = ["ComponentResource", "group", "moved_from_aliases", "parent_of", "providers_of", "components_of"]


class ComponentResource:
    """A group of resources with a type and a name, as in Pulumi."""

    def __init__(self, t: str, name: str, props: Any = None, opts: ResourceOptions | None = None,
                 remote: bool = False):
        from .resource import _check_no_token, address_segment

        origin = node_origin()
        if remote:
            raise BuldozError("remote components are not supported (12 § B9)", origin)
        if not isinstance(t, str) or not t:
            raise BuldozError("ComponentResource needs a type string, e.g. 'acme:index:Network'", origin)
        _check_no_token(name, "a component name", origin)
        segment = address_segment(name, None, origin)
        opts = opts or ResourceOptions()
        parent = opts.parent if opts.parent is not None else current_group()
        prefix = getattr(parent, "_address_prefix", "") if parent is not None else ""
        self._type, self._name, self._origin = t, name, origin
        self._parent = parent
        self._address_prefix = f"{prefix}/{segment}" if prefix else segment
        self._providers: dict[str, Any] = dict(providers_of(parent))
        self._providers.update(_providers_option(opts, origin))
        state = program()
        if self._address_prefix in state.components:
            first = state.components[self._address_prefix]._origin
            raise BuldozError(
                f"component {self._address_prefix!r} is declared twice "
                f"(first at {first.get('file')}:{first.get('line')})",
                origin,
            )
        state.components[self._address_prefix] = self

    def register_outputs(self, outputs: Mapping[str, Any] | None = None) -> None:
        """Accepted for Pulumi compatibility; components have no outputs of their own."""

    @property
    def address_prefix(self) -> str:
        return self._address_prefix

    def __repr__(self) -> str:
        return f"<component {self._type} {self._address_prefix}>"


class _Group(ComponentResource):
    """The anonymous component behind ``with buldoz.group(...)``."""

    def __init__(self, name: str, key: str | None, opts: ResourceOptions | None, moved_from: Any = None):
        from .options import Stack
        from .resource import address_segment

        origin = node_origin()
        if moved_from is not None and not isinstance(moved_from, Stack):
            raise BuldozError("group(moved_from=) takes Stack(name, prefix)", origin)
        self._moved_from = moved_from
        segment = address_segment(name, key, origin)
        super().__init__("buldoz:index:Group", name, None, opts)
        prefix = getattr(self._parent, "_address_prefix", "") if self._parent is not None else ""
        state = program()
        state.components.pop(self._address_prefix, None)
        self._address_prefix = f"{prefix}/{segment}" if prefix else segment
        state.components[self._address_prefix] = self


@contextlib.contextmanager
def group(name: str, key: str | None = None, opts: ResourceOptions | None = None,
          moved_from: Any = None) -> Iterator[ComponentResource]:
    """``with group("network"):`` — resources declared inside get the prefix
    ``network/`` (an anonymous component, 12 § B5). ``moved_from=Stack("legacy",
    "net")``: every resource inside gets an alias to the same address in stack
    ``legacy`` with this group's prefix replaced by ``net`` (14)."""
    scope = _Group(name, key, opts, moved_from)
    stack = program().component_stack
    stack.append(scope)
    try:
        yield scope
    finally:
        stack.pop()


def moved_from_aliases(address: str) -> list[dict[str, str]]:
    """Aliases of ``address`` from the enclosing ``group(moved_from=)`` scopes, innermost first."""
    out = []
    for scope in reversed(program().component_stack):
        source = getattr(scope, "_moved_from", None)
        prefix = scope._address_prefix
        if source is None or not address.startswith(prefix + "/"):
            continue
        rest = address[len(prefix) + 1:]
        out.append({"stack": source.name, "address": f"{source.prefix.strip('/')}/{rest}" if source.prefix else rest})
    return out


def current_group() -> ComponentResource | None:
    stack = program().component_stack
    return stack[-1] if stack else None


def parent_of(opts: ResourceOptions) -> Any:
    return opts.parent if opts.parent is not None else current_group()


def providers_of(parent: Any) -> dict[str, Any]:
    return dict(getattr(parent, "_providers", {}) or {})


def components_of(parent: Any) -> list[dict[str, str]]:
    """Component chain of a parent, outermost first, for ``origin.components``."""
    chain = []
    while isinstance(parent, ComponentResource):
        chain.append({"type": parent._type, "name": parent._name})
        parent = parent._parent
    return list(reversed(chain))


def _providers_option(opts: ResourceOptions, origin: Any) -> dict[str, Any]:
    from .resource import Provider

    out: dict[str, Any] = {}
    providers = opts.providers
    if isinstance(providers, Mapping):
        items = list(providers.values())
    elif providers is None:
        items = []
    else:
        items = list(providers)
    if opts.provider is not None:
        items.append(opts.provider)
    for provider in items:
        if not isinstance(provider, Provider):
            raise BuldozError("providers= takes Provider instances", origin)
        out[provider.ns] = provider
    return out
