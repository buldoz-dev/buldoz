"""Fault-injection HTTP proxy for AWS-compatible endpoints (M3)."""

from .client import FaultClient
from .proxy import FaultProxy

__all__ = ["FaultClient", "FaultProxy"]
