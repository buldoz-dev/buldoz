"""Fake cloud daemon: serves ``cloud.*`` and ``control.*`` over a unix socket
(PROTOCOL.md).

    python -m buldoz_fake.daemon --socket <path> --registry <bundle-dir>

Each connection is handled by its own thread; the cloud itself is guarded by
one lock. Backend-side crash points (C2/C3) hold the response of the matching
call after it has been performed, publish an event the harness long-polls
with ``control.wait_event``, and either deliver the response
(``control.release``) or drop the connection without answering
(``control.abandon``) — the harness SIGKILLs the engine in between.
"""

from __future__ import annotations

import argparse
import itertools
import os
import signal
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import framing
from .cloud import FakeCloud, FakeError
from .registry import FakeRegistry

CLOUD_METHODS = {
    "whoami", "config", "create", "read", "update", "delete", "tag", "untag", "list", "poll",
    "put_secret", "get_secret", "secret_meta", "find_by_token", "events", "kms_wrap", "kms_unwrap", "owned_types",
    "simulate",
}
CONTROL_METHODS = {
    "mutate", "delete", "create", "fail", "lose_response", "crash_at", "lag", "list_lag", "throttle", "lro",
    "profile", "extension", "stable_computed", "calls", "objects", "reset", "events_expire", "respell",
    "deny_credentials", "expire_credentials", "kms_restrict", "owned_types", "latency", "observe_progress", "list_pages",
    "lose_operation", "calm", "settle", "returns_existing", "enforce_permissions", "permissions", "check_answer",
    "propagation", "functions", "missing",
}
DAEMON_CONTROL = {"wait_event", "release", "abandon", "ping", "inflight"}


class _Hold:
    def __init__(self, event: dict[str, Any]):
        self.event = event
        self.decided = threading.Event()
        self.deliver = True


class Daemon:
    def __init__(self, cloud: FakeCloud):
        self.cloud = cloud
        self.events_cv = threading.Condition()
        self.pending_events: list[dict[str, Any]] = []
        self.holds: dict[int, _Hold] = {}
        self.ids = itertools.count(1)
        # cloud calls received and not yet answered, per op: {op: [now, peak]}
        self._in_flight: dict[str, list[int]] = {}
        self._inflight_mutex = threading.Lock()

    # ------------------------------------------------------------------ dispatch

    def handle(self, method: str, params: dict[str, Any]) -> tuple[dict[str, Any], _Hold | None]:
        """Returns (reply, hold): a non-None hold means: wait for the harness."""
        group, _, name = method.partition(".")
        try:
            if group == "cloud" and name in CLOUD_METHODS:
                auth = params.pop("auth", None)
                delay = 0.0
                self._enter(name)
                try:
                    with self.cloud.lock:
                        delay = self.cloud.take_latency(name)
                        try:
                            self.cloud.check_auth(name, auth, params)
                            result = getattr(self.cloud, name)(**params)
                        finally:
                            self.cloud.current_auth = None
                        rule = self.cloud.crash_rule_for(name, params.get("type"),
                                                         result if isinstance(result, dict) else {})
                finally:
                    if delay:  # control.latency: the call takes time, outside the cloud lock
                        time.sleep(delay)
                    self._leave(name)
                hold = self._hold(rule, name, params, result) if rule else None
                return {"result": result}, hold
            if group == "control" and name in DAEMON_CONTROL:
                return {"result": getattr(self, "_" + name)(**params)}, None
            if group == "control" and name in CONTROL_METHODS:
                with self.cloud.lock:
                    result = getattr(self.cloud, "control_" + name)(**params)
                if name == "reset":
                    self._reset_events()
                return {"result": result}, None
            raise FakeError("Fatal", "BadRequest", f"unknown method {method!r}")
        except FakeError as exc:
            return {"error": exc.to_wire()}, None
        except (TypeError, KeyError, ValueError, AttributeError) as exc:
            return {"error": {"class": "Fatal", "code": "BadRequest", "message": f"{type(exc).__name__}: {exc}"}}, None
        except Exception as exc:  # noqa: BLE001 - a fake bug must answer, not drop the connection
            return {"error": {"class": "Fatal", "code": "InternalError", "message": f"{type(exc).__name__}: {exc}"}}, None

    # ------------------------------------------------------------------ in-flight calls

    def _enter(self, op: str) -> None:
        with self._inflight_mutex:
            slot = self._in_flight.setdefault(op, [0, 0])
            slot[0] += 1
            slot[1] = max(slot[1], slot[0])

    def _leave(self, op: str) -> None:
        with self._inflight_mutex:
            self._in_flight[op][0] -= 1

    def _inflight(self, reset: bool = False) -> dict[str, int]:
        """``control.inflight``: the most calls of each op in flight at once
        since the last reset (``reset``: start counting again after answering)."""
        with self._inflight_mutex:
            out = {op: peak for op, (_, peak) in sorted(self._in_flight.items())}
            if reset:
                self._in_flight = {op: [now, now] for op, (now, _) in self._in_flight.items() if now}
            return out

    # ------------------------------------------------------------------ crash holds

    def _hold(self, rule: dict[str, Any], op: str, params: dict[str, Any], result: Any) -> _Hold:
        event = {
            "id": next(self.ids),
            "point": rule["point"],
            "op": op,
            "type": params.get("type"),
            "client_token": params.get("client_token"),
            "pending": result.get("pending") if isinstance(result, dict) else None,
            "done_pid": (result.get("done") or {}).get("pid") if isinstance(result, dict) else None,
        }
        hold = _Hold(event)
        with self.events_cv:
            self.holds[event["id"]] = hold
            self.pending_events.append(event)
            self.events_cv.notify_all()
        return hold

    def _wait_event(self, timeout: float = 10.0) -> dict[str, Any] | None:
        with self.events_cv:
            if not self.pending_events:
                self.events_cv.wait(timeout=float(timeout))
            return self.pending_events.pop(0) if self.pending_events else None

    def _decide(self, event_id: int, deliver: bool) -> dict[str, Any]:
        with self.events_cv:
            hold = self.holds.pop(int(event_id), None)
        if hold is None:
            raise FakeError("NotFound", "NoSuchEvent", f"no held response {event_id}")
        hold.deliver = deliver
        hold.decided.set()
        return {}

    def _release(self, event_id: int) -> dict[str, Any]:
        return self._decide(event_id, True)

    def _abandon(self, event_id: int) -> dict[str, Any]:
        return self._decide(event_id, False)

    def _ping(self) -> dict[str, Any]:
        return {"pid": os.getpid()}

    def _reset_events(self) -> None:
        self._inflight(reset=True)
        with self.events_cv:
            for hold in self.holds.values():
                hold.deliver = False
                hold.decided.set()
            self.holds.clear()
            self.pending_events.clear()


class _Handler(socketserver.BaseRequestHandler):
    daemon: Daemon  # set on the subclass by serve()

    def handle(self) -> None:
        sock: socket.socket = self.request
        while True:
            try:
                request = framing.recv(sock)
            except (ConnectionError, OSError):
                return
            if request is None:
                return
            reply, hold = self.daemon.handle(request.get("method", ""), request.get("params") or {})
            if hold is not None:
                hold.decided.wait()
                if not hold.deliver:
                    return  # drop the connection: the response is never read
            reply["id"] = request.get("id")
            try:
                framing.send(sock, reply)
            except (ConnectionError, OSError):
                return


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def serve(socket_path: str, registry_dir: str) -> None:
    cloud = FakeCloud(FakeRegistry(registry_dir))
    handler = type("Handler", (_Handler,), {"daemon": Daemon(cloud)})
    path = Path(socket_path)
    if path.exists():
        path.unlink()
    with _Server(str(path), handler) as server:
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
        print(f"fake cloud listening on {path}", file=sys.stderr, flush=True)
        server.serve_forever()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="buldoz-fake-daemon", description=__doc__)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--registry", required=True, help="fake registry bundle directory")
    args = parser.parse_args(argv)
    serve(args.socket, args.registry)


if __name__ == "__main__":
    main()
