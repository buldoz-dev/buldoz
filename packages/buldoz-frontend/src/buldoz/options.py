"""``ResourceOptions`` and friends (12 § A6, § B4).

Mapping to the IR (12 § A6):

======================  ==============================================
protect                 lifecycle.protect
retain_on_delete        lifecycle.retain_on_delete
ignore_changes          lifecycle.ignore_changes (snake paths → registry paths)
replace_on_changes      lifecycle.replace_on_paths
replacement_trigger     lifecycle.replace_on
delete_before_replace   lifecycle.create_before_destroy = false
depends_on              lifecycle.depends_on
custom_timeouts         lifecycle.timeouts (Go durations → ISO 8601)
aliases                 aliases
import_                 adopt
parent                  address prefix (components, 6c)
provider                backend
additional_secret_outputs  sensitive_paths
======================  ==============================================
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ._program import BuldozError

__all__ = ["Alias", "CustomTimeouts", "ResourceOptions", "go_duration_to_iso"]

_SUPPORTED = {
    "parent", "provider", "providers", "depends_on", "protect", "retain_on_delete", "ignore_changes",
    "replace_on_changes", "replacement_trigger", "delete_before_replace", "custom_timeouts", "aliases",
    "import_", "additional_secret_outputs",
}
# Pulumi options Buldoz does not have, with the hint of 12 § B9.
_UNSUPPORTED = {
    "transformations": "Buldoz has no resource transformations: build the properties in Python before the call",
    "transforms": "Buldoz has no resource transforms: build the properties in Python before the call",
    "hooks": "Buldoz has no resource hooks",
    "deleted_with": "deleted_with is not supported (12 § B9): the planner orders deletes from dependencies",
    "version": "provider versions are pinned in buldoz.toml [providers] / [registries], not per resource",
    "plugin_download_url": "provider sources are set in buldoz.toml [providers]",
    "urn": "Buldoz has no URNs: resources are identified by their address (12 § A2)",
    "id": "to take over an existing resource use import_ (adopt)",
    "hide_diffs": "hide_diffs is not supported",
    "retain_on_delete_with": "not supported",
}


class ResourceOptions:
    """Resource options, as in Pulumi (12 § B4)."""

    def __init__(self, **options: Any):
        for name in options:
            if name in _UNSUPPORTED:
                raise BuldozError(f"ResourceOptions({name}=…): {_UNSUPPORTED[name]}")
            if name not in _SUPPORTED:
                raise BuldozError(f"ResourceOptions has no option {name!r}")
        self.parent = options.get("parent")
        self.provider = options.get("provider")
        self.providers = options.get("providers")
        self.depends_on = list(options.get("depends_on") or [])
        self.protect = options.get("protect")
        self.retain_on_delete = options.get("retain_on_delete")
        self.ignore_changes = list(options.get("ignore_changes") or [])
        self.replace_on_changes = list(options.get("replace_on_changes") or [])
        self.replacement_trigger = options.get("replacement_trigger")
        self.delete_before_replace = options.get("delete_before_replace")
        self.custom_timeouts = options.get("custom_timeouts")
        self.aliases = list(options.get("aliases") or [])
        self.import_ = options.get("import_")
        self.additional_secret_outputs = list(options.get("additional_secret_outputs") or [])

    @staticmethod
    def merge(base: ResourceOptions | None, extra: ResourceOptions | None) -> ResourceOptions:
        if base is None:
            return extra or ResourceOptions()
        if extra is None:
            return base
        merged = ResourceOptions()
        for key in vars(base):
            mine, theirs = getattr(base, key), getattr(extra, key)
            if isinstance(mine, list):
                setattr(merged, key, [*mine, *theirs])
            else:
                setattr(merged, key, theirs if theirs is not None else mine)
        return merged


@dataclass
class CustomTimeouts:
    create: str | None = None
    update: str | None = None
    delete: str | None = None

    def to_ir(self) -> dict[str, str]:
        return {op: go_duration_to_iso(value) for op, value in vars(self).items() if value is not None}


@dataclass(frozen=True)
class Stack:
    """Another stack of the store, with an address prefix in it: the source of
    ``group(..., moved_from=Stack("legacy", "network"))`` (14 § Declaring a move)."""

    name: str
    prefix: str = ""


@dataclass
class Alias:
    """A previous identity of a resource (01 § Aliases). ``name`` (default: the
    resource's name), ``parent`` (default: the resource's parent), ``stack``
    (default: this stack — a different stack means a move between stacks, 14)."""

    name: str | None = None
    parent: Any = None
    stack: str | None = None
    key: str | None = None


@dataclass
class Adopt:
    """Buldoz extension accepted as ``ResourceOptions(import_=Adopt(...))``
    (01 § Adopt): ``identifier`` as for ``import_``; ``if_missing``: ``"fail"``
    (default) or ``"create"``; ``takeover``: adopt an object carrying another
    store's ownership markers (journaled with its previous owner). Pulumi's
    plain ``import_=<id>`` is ``Adopt(<id>)``."""

    identifier: Any
    if_missing: str = "fail"
    takeover: bool = False


_GO_UNIT = {"h": 3600, "m": 60, "s": 1, "ms": 0.001, "us": 1e-6, "µs": 1e-6, "ns": 1e-9}
_GO_PART = re.compile(r"(\d+(?:\.\d+)?)(h|ms|us|µs|ns|m|s)")


def go_duration_to_iso(value: str) -> str:
    """``"1h30m"`` → ``"PT1H30M"`` (Pulumi's custom_timeouts use Go durations;
    the IR uses ISO 8601). ISO input is passed through."""
    if not isinstance(value, str) or not value:
        raise BuldozError(f"invalid duration {value!r}")
    if value.startswith("P"):
        return value
    position, seconds = 0, 0.0
    for match in _GO_PART.finditer(value):
        if match.start() != position:
            break
        seconds += float(match[1]) * _GO_UNIT[match[2]]
        position = match.end()
    if position != len(value):
        raise BuldozError(f"invalid duration {value!r} (Go style like '30m', '1h30m', or ISO 8601)")
    whole = round(seconds)
    if whole <= 0:
        raise BuldozError(f"duration {value!r} rounds to 0 seconds")
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    return "PT" + (f"{hours}H" if hours else "") + (f"{minutes}M" if minutes else "") + (f"{secs}S" if secs else "")
