"""Buldoz fake cloud: an in-memory cloud driven by the fake registry bundle
(docs/specs/m0/fake-registry), served by a daemon with a test control API
(docs/plan/step4-wire-protocol.md). The fake provider plugin is a thin client."""

from typing import TYPE_CHECKING, Any

from .client import CloudError, FakeCloudClient
from .registry import FakeRegistry

if TYPE_CHECKING:  # pragma: no cover
    from .cloud import FakeCloud

__all__ = ["CloudError", "FakeCloud", "FakeCloudClient", "FakeRegistry"]


def __getattr__(name: str) -> Any:
    """``FakeCloud`` on first use: the provider process (launched once per
    backend and phase in plain mode) never needs the cloud itself."""
    if name == "FakeCloud":
        from .cloud import FakeCloud

        return FakeCloud
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
