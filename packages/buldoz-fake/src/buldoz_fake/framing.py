"""Length-prefixed JSON frames: 4-byte big-endian length, then UTF-8 JSON
(same framing as store-rpc, packages/buldoz-store/.../PROTOCOL.md)."""

from __future__ import annotations

import json
import socket
import struct
from typing import Any


def send(sock: socket.socket, message: dict[str, Any]) -> None:
    payload = json.dumps(message, ensure_ascii=False, sort_keys=True).encode("utf-8")
    sock.sendall(struct.pack(">I", len(payload)) + payload)


def _read_exact(sock: socket.socket, n: int) -> bytes | None:
    chunks, remaining = [], n
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def recv(sock: socket.socket) -> dict[str, Any] | None:
    """Next frame, or None on a clean end of stream."""
    header = _read_exact(sock, 4)
    if header is None:
        return None
    (length,) = struct.unpack(">I", header)
    body = _read_exact(sock, length)
    if body is None:
        return None
    return json.loads(body)
