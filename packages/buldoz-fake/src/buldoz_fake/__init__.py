"""Buldoz fake cloud: an in-memory cloud driven by the fake registry bundle
(docs/specs/m0/fake-registry), served by a daemon with a test control API
(docs/plan/step4-wire-protocol.md). The fake provider plugin is a thin client."""

from .client import CloudError, FakeCloudClient
from .cloud import FakeCloud
from .registry import FakeRegistry

__all__ = ["CloudError", "FakeCloud", "FakeCloudClient", "FakeRegistry"]
