"""Client of the fake cloud daemon (used by the fake provider and by tests).

One socket per client; calls are serialized on it. Thread-safe: use one
client per thread for concurrent calls (a held crash response blocks its
connection)."""

from __future__ import annotations

import itertools
import socket
import threading
from typing import Any

from buldoz_provider.errors import CloudError

from . import framing

__all__ = ["CloudError", "ConnectionDropped", "FakeCloudClient"]


class ConnectionDropped(Exception):
    """The daemon closed the connection without answering (crash point abandoned)."""


class FakeCloudClient:
    def __init__(self, socket_path: str, timeout: float | None = 60.0):
        self.socket_path = socket_path
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.settimeout(timeout)
        self._sock.connect(socket_path)
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def call(self, method: str, /, **params: Any) -> Any:
        with self._lock:
            request_id = next(self._ids)
            framing.send(self._sock, {"id": request_id, "method": method, "params": params})
            reply = framing.recv(self._sock)
        if reply is None:
            raise ConnectionDropped(method)
        if "error" in reply:
            raise CloudError(reply["error"])
        return reply["result"]

    def cloud(self, op: str, /, **params: Any) -> Any:
        return self.call("cloud." + op, **params)

    def control(self, op: str, /, **params: Any) -> Any:
        return self.call("control." + op, **params)

    def close(self) -> None:
        self._sock.close()

    def __enter__(self) -> FakeCloudClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
