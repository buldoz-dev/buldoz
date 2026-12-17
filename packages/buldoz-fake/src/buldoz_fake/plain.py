"""The fake provider's plain tfplugin6 surface (step 4b): what any Terraform
tool sees, independent of the daemon's ``extension`` flag.

buldoz-python's registry-driven surface (``buldoz_provider.plain``: value
encodings, schemas, blocking applies, diagnostics) over the daemon; the fake
adds its names (``fake_<type>``, ``fake_caller_identity``) and the
``BULDOZ_FAKE_PLAIN_UNLISTED`` test knob.
"""

from __future__ import annotations

import os
import threading

from buldoz_provider.plain import Provider as _RegistryProvider
from buldoz_provider.plain import tf_schema, tf_type_name

from .client import FakeCloudClient
from .registry import FakeRegistry

__all__ = ["IDENTITY_DATA_SOURCE", "Provider", "tf_schema", "tf_type_name"]

IDENTITY_DATA_SOURCE = "fake_caller_identity"


class Provider(_RegistryProvider):
    identity_data_source = IDENTITY_DATA_SOURCE
    default_partition = "fake"

    def __init__(self, registry: FakeRegistry, socket_path: str | None = None):
        super().__init__(registry)
        self._socket = socket_path
        self._local = threading.local()

    def _unlisted(self) -> set[str]:
        """BULDOZ_FAKE_PLAIN_UNLISTED=<type>,…: those types get no ListResource,
        like provider resources without list support (WP-05, step 17)."""
        return {t for t in os.environ.get("BULDOZ_FAKE_PLAIN_UNLISTED", "").split(",") if t}

    def _cloud(self) -> FakeCloudClient:
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._local.client = FakeCloudClient(self._socket, timeout=None)
        return client
