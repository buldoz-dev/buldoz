"""Test-side control of a running fault proxy (in-process or subprocess)."""

from __future__ import annotations

import json
import urllib.request
from typing import Any

from .proxy import CONTROL_PREFIX


class FaultClient:
    def __init__(self, url: str, timeout: float = 30.0):
        self.url = url.rstrip("/")
        self.timeout = timeout

    def _call(self, method: str, path: str, body: Any = None, timeout: float | None = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(f"{self.url}{CONTROL_PREFIX}{path}", data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:  # noqa: S310 (local URL)
            return json.loads(resp.read() or b"null")

    def add(self, fault: dict[str, Any], match: dict[str, Any] | None = None, *, times: int | None = None,
            skip: int = 0) -> int:
        spec: dict[str, Any] = {"match": match or {}, "fault": fault, "skip": skip}
        if times is not None:
            spec["times"] = times
        return self._call("POST", "/rules", spec)["id"]

    def rules(self) -> list[dict[str, Any]]:
        return self._call("GET", "/rules")

    def clear(self) -> None:
        self._call("DELETE", "/rules")

    def release(self, rule_id: int | None = None) -> None:
        self._call("POST", "/release", {"id": rule_id})

    def log(self, since: int = 0) -> list[dict[str, Any]]:
        return self._call("GET", f"/log?since={since}")

    def wait(self, timeout: float = 30.0) -> dict[str, Any] | None:
        return self._call("POST", "/wait", {"timeout": timeout}, timeout=timeout + 10)

    # Shorthands ---------------------------------------------------------------

    def error(self, status: int, match: dict[str, Any], *, code: str | None = None, times: int = 1,
              forward: bool = False, skip: int = 0) -> int:
        fault: dict[str, Any] = {"kind": "error", "status": status, "forward": forward}
        if code:
            fault["code"] = code
        return self.add(fault, match, times=times, skip=skip)

    def reset(self, match: dict[str, Any], *, forward: bool = False, times: int = 1, skip: int = 0) -> int:
        return self.add({"kind": "reset", "forward": forward}, match, times=times, skip=skip)

    def hold(self, match: dict[str, Any], *, when: str = "after", times: int = 1) -> int:
        return self.add({"kind": "hold", "when": when}, match, times=times)

    def lro(self, match: dict[str, Any] | None = None, *, polls: int | None = None) -> int:
        fault: dict[str, Any] = {"kind": "lro"}
        if polls is not None:
            fault["polls"] = polls
        return self.add(fault, match or {})
