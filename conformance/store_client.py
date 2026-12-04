"""Minimal store-rpc client (packages/buldoz-store/src/buldoz_store/PROTOCOL.md).

The ST-* suite reaches a state store only through this: a subprocess speaking
length-prefixed JSON. The command comes from ``BULDOZ_STORE_RPC`` (default
``<python> -m buldoz_store.rpc``), so another implementation (the Rust
engine's ``bdz internal store-rpc``) runs the same tests unchanged.
"""

from __future__ import annotations

import json
import os
import shlex
import struct
import subprocess
import sys
import tempfile
from typing import Any

__all__ = ["RpcError", "StoreProcess", "default_command"]


def default_command() -> list[str]:
    env = os.environ.get("BULDOZ_STORE_RPC")
    return shlex.split(env) if env else [sys.executable, "-m", "buldoz_store.rpc"]


class RpcError(Exception):
    """An error response (or a dead server: code ``ProcessDied``)."""

    def __init__(self, code: str, message: str = "", details: dict[str, Any] | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details or {}


class StoreProcess:
    """One store-rpc server process. Not thread-safe: one per thread."""

    def __init__(self, url: str, *, test_mode: bool = True, command: list[str] | None = None):
        args = (command or default_command()) + ["--store", url]
        if test_mode:
            args.append("--test-mode")
        self._stderr = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._stderr
        )
        self._next_id = 0

    def call(self, method: str, **params: Any) -> Any:
        self._next_id += 1
        body = json.dumps({"id": self._next_id, "method": method, "params": params}).encode()
        try:
            self.proc.stdin.write(struct.pack(">I", len(body)) + body)
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            raise self._died() from None
        (length,) = struct.unpack(">I", self._read(4))
        message = json.loads(self._read(length))
        if message.get("id") != self._next_id:
            raise RpcError("BadResponse", f"response id {message.get('id')} != {self._next_id}")
        if "error" in message:
            err = message["error"]
            raise RpcError(err.get("code", "?"), err.get("message", ""), err.get("details"))
        return message.get("result")

    def _read(self, n: int) -> bytes:
        chunks, remaining = [], n
        while remaining:
            chunk = self.proc.stdout.read(remaining)
            if not chunk:
                raise self._died()
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _died(self) -> RpcError:
        self.proc.poll()
        self._stderr.seek(0)
        tail = self._stderr.read()[-2000:].decode("utf-8", "replace")
        return RpcError("ProcessDied", f"exit={self.proc.returncode} stderr={tail}")

    def kill(self) -> None:
        """SIGKILL: no flush, no cleanup — a real crash."""
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=10)
            except (subprocess.TimeoutExpired, OSError):
                self.kill()
        self._stderr.close()

    def __enter__(self) -> StoreProcess:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
