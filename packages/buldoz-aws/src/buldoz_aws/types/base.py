"""Per-type drivers: the only AWS-specific code per resource type.

A driver translates between the registry's CloudFormation-shaped properties
and one service's API. It never decides *what* to do (that is the registry
entry plus the engine); it only knows *how* to create, read, change, tag,
list and delete one type. ``AwsCloud`` (cloud.py) builds views and selectors
on top of these primitives.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from buldoz_fake.client import CloudError
from buldoz_fake.registry import TypeSpec

from ..errors import cloud_error

Props = dict[str, Any]
Identifier = dict[str, Any]


@dataclass
class Ctx:
    """What a driver call needs: botocore clients for the instance, the instance and its type spec."""

    clients: Any  # cloud.Clients: .get(service) -> botocore client for the instance's region
    instance: dict[str, Any]  # {partition, account, region}
    spec: TypeSpec

    def client(self, service: str) -> Any:
        return self.clients.get(service)


@dataclass
class Found:
    """One object read from AWS: its identifier, CloudFormation-shaped properties, creation time."""

    identifier: Identifier
    properties: Props
    created_at: float | None = None


class Driver:
    type_name: str = ""
    service: str = ""  # botocore service for op families and rates

    # -- required --------------------------------------------------------------
    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        raise NotImplementedError

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        """The object, or ``CloudError`` NotFound."""
        raise NotImplementedError

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        raise NotImplementedError

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        """Patch semantics (fake daemon `update`): given keys set, ``None`` = back to the default."""
        raise cloud_error("Invalid", "UpdateUnsupported", f"{self.type_name} has no updatable properties")

    # -- tags (types with ownership tags) ----------------------------------------
    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        raise cloud_error("Invalid", "TagsUnsupported", f"{self.type_name} has no tags")

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        raise cloud_error("Invalid", "TagsUnsupported", f"{self.type_name} has no tags")

    # -- composites ----------------------------------------------------------------
    def update_step(self, ctx: Ctx, identifier: Identifier, step: str, props: Props, current: Found) -> None:
        raise cloud_error("Invalid", "NoSteps", f"{self.type_name} is not composite")

    def delete_step(self, ctx: Ctx, identifier: Identifier, step: str) -> None:
        raise cloud_error("Invalid", "NoSteps", f"{self.type_name} has no delete step {step!r}")

    # -- listing ---------------------------------------------------------------------
    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        """Every object of the type in the instance (bulk types)."""
        raise cloud_error("Invalid", "NoListApi", f"{self.type_name} has no list API")

    def list_tagged(self, ctx: Ctx, tags: dict[str, str]) -> Iterator[Found]:
        """Objects carrying all ``tags``. Default: list everything, filter client-side
        (``observe.tag_filter: client``); EC2 drivers filter server-side."""
        for found in self.list_all(ctx):
            current = tags_of(found.properties)
            if all(current.get(k) == v for k, v in tags.items()):
                yield found

    def read_many(self, ctx: Ctx, identifiers: list[Identifier]) -> tuple[list[Found], list[Identifier]]:
        """(found, absent) for ``by_ids``. Default: one read per identifier."""
        found, absent = [], []
        for identifier in identifiers:
            try:
                found.append(self.read(ctx, identifier))
            except CloudError as exc:
                if exc.error_class != "NotFound":
                    raise
                absent.append(identifier)
        return found, absent

    def children(self, ctx: Ctx, parent_id: str) -> Iterator[Found]:
        raise cloud_error("Invalid", "NoChildren", f"{self.type_name} has no parent")

    # -- Cloud Control (M3) -------------------------------------------------------------
    def cc_desired(self, ctx: Ctx, props: Props, tags: dict[str, str] | None) -> Props:
        """``DesiredState`` of a Cloud Control create: the CloudFormation-shaped
        properties (the registry's names) plus the tags."""
        desired = drop_none(props)
        if tags:
            desired["Tags"] = tag_list(tags)
        return desired


# --------------------------------------------------------------------------- helpers


def tags_of(props: Props) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in props.get("Tags") or []}


def tag_list(tags: dict[str, str] | Iterable[tuple[str, str]]) -> list[dict[str, str]]:
    items = tags.items() if isinstance(tags, dict) else tags
    return [{"Key": k, "Value": v} for k, v in sorted(items)]


def drop_none(values: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in values.items() if v is not None}


def default_of(ctx: Ctx, prop: str) -> Any:
    """Registry default of a property (``None`` when it has none)."""
    return ctx.spec.meta(prop).get("default")


def paginate(client: Any, operation: str, key: str, **params: Any) -> Iterator[Any]:
    for page in client.get_paginator(operation).paginate(**params):
        yield from page.get(key) or []
