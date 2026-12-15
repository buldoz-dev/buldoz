"""Tag property values in both registry formats (02 ``ownership.tag_format``):
``list_kv`` ``[{Key, Value}]`` and ``map`` ``{k: v}``. The daemon's ``tag``
operation always takes the list form."""

from __future__ import annotations

from typing import Any

__all__ = ["tag_map", "tags_in_format", "tags_list"]


def tag_map(value: Any) -> dict[str, str]:
    """A tag property's value in either format → ``{k: v}``."""
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {t["Key"]: t.get("Value", "") for t in value or []}


def tags_list(tags: dict[str, str]) -> list[dict[str, str]]:
    """``{k: v}`` → ``[{Key, Value}]``, sorted by key."""
    return [{"Key": k, "Value": v} for k, v in sorted(tags.items())]


def tags_in_format(tags: dict[str, str], tag_format: str | None) -> Any:
    """``{k: v}`` as a tag property value: a map for ``map``, else ``list_kv``."""
    return dict(sorted(tags.items())) if tag_format == "map" else tags_list(tags)
