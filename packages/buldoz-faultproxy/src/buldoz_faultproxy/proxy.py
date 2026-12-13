"""A fault-injection reverse proxy for AWS-compatible HTTP endpoints (M3).

Point a client's endpoint (``AWS_ENDPOINT_URL``) at the proxy; it forwards
every request to the upstream (Floci, or any AWS-shaped endpoint) unchanged —
the ``Host`` header included, so SigV4 signatures stay as the client computed
them — and applies the first matching *rule* to it. Rules come from tests
through a small control API (``/__faults/…`` on the same port, see
``client.FaultClient``).

A rule is ``{"match": {...}, "fault": {...}, "times": n, "skip": n}``:

- ``match`` (all keys optional, all must hold): ``service`` (the SigV4
  credential scope's service: ``sqs``, ``ec2``, ``cloudcontrolapi``…),
  ``action`` (``CreateQueue``; a list means any of them), ``method``,
  ``path_contains``, ``body_contains``.
- ``times``: how many matching requests the fault applies to (default 1;
  ``-1`` = every one). ``skip``: matching requests passed through untouched
  before the fault starts applying (default 0).
- ``fault.kind``:

  ``error``  answer ``status`` (429, 500, 503…) with an AWS error body in the
             request's protocol (JSON, query, EC2, S3), ``code``/``message``
             optional. ``forward: true`` sends the request upstream first: the
             change happens, the client sees the error.
  ``reset``  close the connection without an answer (TCP RST). ``forward:
             true`` = after the upstream applied the request: "the create
             succeeded, the response was lost".
  ``delay``  wait ``seconds`` before forwarding.
  ``hold``   park the request (``when: before`` the upstream, or ``after``:
             applied, answer withheld) until released; raises an event (crash
             harness: SIGKILL the client while it waits).
  ``lro``    long-running operation for Cloud Control: while active, its
             ``CreateResource``/``UpdateResource``/``DeleteResource`` and
             ``GetResourceRequestStatus`` answers are rewritten to
             ``IN_PROGRESS`` (terminal fields stripped) for the first
             ``polls`` status reads of each request token (default: until
             released); raises an event per token on its first rewrite.

Every proxied request is logged (``log``) with its service, action, status,
the rule that touched it and, for Cloud Control, the request token.
"""

from __future__ import annotations

import http.client
import json
import re
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

CONTROL_PREFIX = "/__faults"
HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "upgrade", "te", "trailer",
              "content-length"}
_SCOPE = re.compile(r"Credential=[^/,]+/\d{8}/([^/,]+)/([^/,]+)/aws4_request")
CLOUDCONTROL_LRO_ACTIONS = {"CreateResource", "UpdateResource", "DeleteResource", "GetResourceRequestStatus"}
# S3 is REST: name the operations the AWS provider uses from method + subresource.
_S3_SUBRESOURCES = ("tagging", "versioning", "encryption", "publicAccessBlock", "ownershipControls",
                    "object-lock", "lifecycle", "location", "policy", "acl")
_DEFAULT_CODES = {  # protocol → status → code
    "json": {429: "ThrottlingException", 500: "InternalFailure", 503: "ServiceUnavailable"},
    "query": {429: "Throttling", 500: "InternalFailure", 503: "ServiceUnavailable"},
    "ec2": {429: "RequestLimitExceeded", 500: "InternalError", 503: "Unavailable"},
    "s3": {429: "SlowDown", 500: "InternalError", 503: "SlowDown"},
}


def _s3_action(method: str, path: str, query: str) -> str:
    keys = [k.split("=", 1)[0] for k in query.split("&") if k]
    sub = next((k for k in keys if k in _S3_SUBRESOURCES), "")
    object_key = len([p for p in path.split("/") if p]) > 1
    base = {"PUT": "Put", "GET": "Get", "DELETE": "Delete", "HEAD": "Head", "POST": "Post"}.get(method, method)
    if sub:
        return f"{base}Bucket{sub[0].upper()}{sub[1:]}"
    if object_key:
        return f"{base}Object"
    return {"PUT": "CreateBucket", "DELETE": "DeleteBucket", "HEAD": "HeadBucket",
            "GET": "ListObjects" if path.strip("/") else "ListBuckets"}.get(method, f"{base}Bucket")


class RequestInfo:
    """What a rule can match on, parsed from one request."""

    def __init__(self, method: str, path: str, headers: Any, body: bytes):
        self.method = method
        self.path = path
        self.body = body
        scope = _SCOPE.search(headers.get("Authorization", "") or "")
        self.region, self.service = (scope.group(1), scope.group(2)) if scope else ("", "")
        split = urlsplit(path)
        target = headers.get("X-Amz-Target", "") or ""
        content_type = (headers.get("Content-Type", "") or "").lower()
        if target:
            self.protocol, self.action = "json", target.rsplit(".", 1)[-1]
        elif self.service == "s3":
            self.protocol, self.action = "s3", _s3_action(method, split.path, split.query)
        else:
            self.protocol = "ec2" if self.service == "ec2" else "query"
            fields = parse_qs(body.decode("utf-8", "replace")) if "x-www-form-urlencoded" in content_type else {}
            fields = fields or parse_qs(split.query)
            self.action = (fields.get("Action") or [""])[0]

    def json_body(self) -> dict[str, Any]:
        try:
            return json.loads(self.body or b"{}")
        except ValueError:
            return {}

    def matches(self, match: dict[str, Any]) -> bool:
        for key, want in match.items():
            if key == "service" and self.service != want:
                return False
            if key == "action" and self.action not in (want if isinstance(want, list) else [want]):
                return False
            if key == "method" and self.method != want:
                return False
            if key == "path_contains" and want not in self.path:
                return False
            if key == "body_contains" and want.encode() not in self.body:
                return False
            if key not in ("service", "action", "method", "path_contains", "body_contains"):
                raise ValueError(f"unknown match key {key!r}")
        return True


class Rule:
    KINDS = ("error", "reset", "delay", "hold", "lro")

    def __init__(self, rule_id: int, spec: dict[str, Any]):
        self.id = rule_id
        self.match = dict(spec.get("match") or {})
        unknown = set(self.match) - {"service", "action", "method", "path_contains", "body_contains"}
        if unknown:
            raise ValueError(f"unknown match keys {sorted(unknown)}")
        self.fault = dict(spec["fault"])
        if self.fault.get("kind") not in self.KINDS:
            raise ValueError(f"fault kind must be one of {self.KINDS}, got {self.fault.get('kind')!r}")
        self.times = int(spec.get("times", -1 if self.fault["kind"] == "lro" else 1))
        self.skip = int(spec.get("skip", 0))
        self.seen = 0
        self.applied = 0
        self.released = threading.Event()
        self.polls: dict[str, int] = {}  # lro: status reads rewritten per request token

    @property
    def active(self) -> bool:
        return not self.released.is_set() and (self.times < 0 or self.applied < self.times)

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "match": self.match, "fault": self.fault, "times": self.times, "skip": self.skip,
                "seen": self.seen, "applied": self.applied, "released": self.released.is_set()}


class FaultProxy:
    """The proxy server. ``start()`` serves on a background thread; ``url`` is
    the endpoint to give clients."""

    def __init__(self, upstream: str, host: str = "127.0.0.1", port: int = 0):
        parts = urlsplit(upstream)
        if parts.scheme != "http" or not parts.hostname:
            raise ValueError(f"upstream must be an http:// URL, got {upstream!r}")
        self.upstream = (parts.hostname, parts.port or 80)
        self._lock = threading.Condition()
        self._rules: list[Rule] = []
        self._next_rule = 1
        self._log: list[dict[str, Any]] = []
        self._events: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer((host, port), self._handler_class())
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> FaultProxy:
        self._thread = threading.Thread(target=self._server.serve_forever, name="faultproxy", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.clear()
        self._server.shutdown()
        self._server.server_close()

    # -- control -----------------------------------------------------------------

    def add(self, spec: dict[str, Any]) -> int:
        with self._lock:
            rule = Rule(self._next_rule, spec)
            self._next_rule += 1
            self._rules.append(rule)
            return rule.id

    def clear(self) -> None:
        with self._lock:
            for rule in self._rules:
                rule.released.set()
            self._rules = []
            self._events = []
            self._lock.notify_all()

    def rules(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r.describe() for r in self._rules]

    def release(self, rule_id: int | None = None) -> None:
        with self._lock:
            for rule in self._rules:
                if rule_id is None or rule.id == rule_id:
                    rule.released.set()

    def log(self, since: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            return [e for e in self._log if e["seq"] > since]

    def wait(self, timeout: float = 30.0) -> dict[str, Any] | None:
        """The next event (a request parked by ``hold``, a token first held by
        ``lro``), or ``None`` after ``timeout`` seconds."""
        deadline = time.monotonic() + timeout
        with self._lock:
            while not self._events:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._lock.wait(left)
            return self._events.pop(0)

    def _event(self, **event: Any) -> None:
        with self._lock:
            self._events.append({"at": time.time(), **event})
            self._lock.notify_all()

    def _pick(self, info: RequestInfo) -> Rule | None:
        """The first active matching rule, ``lro`` rules last: an error or a cut
        injected on a status read wins over holding the operation in progress."""
        with self._lock:
            for rule in self._rules:
                if rule.fault["kind"] == "lro" or not rule.active or not info.matches(rule.match):
                    continue
                rule.seen += 1
                if rule.seen <= rule.skip:
                    continue
                rule.applied += 1
                return rule
            if info.service == "cloudcontrolapi" and info.action in CLOUDCONTROL_LRO_ACTIONS:
                for rule in self._rules:
                    if rule.fault["kind"] == "lro" and rule.active and info.matches(rule.match):
                        return rule
            return None

    def _record(self, **entry: Any) -> None:
        with self._lock:
            entry["seq"] = len(self._log) + 1
            entry["at"] = time.time()
            self._log.append(entry)

    # -- serving -------------------------------------------------------------------

    def _forward(self, method: str, path: str, headers: Any, body: bytes) -> tuple[int, list[tuple[str, str]], bytes]:
        conn = http.client.HTTPConnection(*self.upstream, timeout=120)
        try:
            out = {k: v for k, v in headers.items() if k.lower() not in HOP_BY_HOP}
            out["Content-Length"] = str(len(body))
            conn.request(method, path, body=body if body or method not in ("GET", "HEAD") else None, headers=out)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, [(k, v) for k, v in resp.getheaders() if k.lower() not in HOP_BY_HOP], data
        finally:
            conn.close()

    def _lro_rewrite(self, rule: Rule, info: RequestInfo, status: int, data: bytes) -> tuple[bytes, str]:
        """Hold a Cloud Control operation in progress: strip the terminal state."""
        try:
            doc = json.loads(data or b"{}")
        except ValueError:
            return data, ""
        event = doc.get("ProgressEvent")
        if status != 200 or not isinstance(event, dict):
            return data, ""
        token = event.get("RequestToken") or info.json_body().get("RequestToken") or ""
        limit = rule.fault.get("polls")
        with self._lock:
            first = token not in rule.polls
            reads = rule.polls.setdefault(token, 0)
            if info.action == "GetResourceRequestStatus":
                if limit is not None and reads >= int(limit):
                    return data, token  # held long enough: the real status goes through
                rule.polls[token] = reads + 1
        if event.get("OperationStatus") in ("SUCCESS", "FAILED", "CANCEL_COMPLETE"):
            event["OperationStatus"] = "IN_PROGRESS"
            for key in ("ResourceModel", "ErrorCode", "StatusMessage", "RetryAfter"):
                event.pop(key, None)
            if event.get("Operation") == "CREATE":
                event.pop("Identifier", None)  # not known before a real create finishes
        if first:
            self._event(kind="lro", rule=rule.id, action=info.action, request_token=token)
        return json.dumps(doc).encode(), token

    def _error_body(self, info: RequestInfo, status: int, code: str, message: str) -> tuple[list[tuple[str, str]], bytes]:
        if info.protocol == "json":
            return ([("Content-Type", "application/x-amz-json-1.0"), ("x-amzn-ErrorType", code),
                     ("x-amzn-RequestId", "faultproxy")], json.dumps({"__type": code, "message": message}).encode())
        if info.protocol == "ec2":
            xml = (f"<Response><Errors><Error><Code>{code}</Code><Message>{message}</Message></Error></Errors>"
                   "<RequestID>faultproxy</RequestID></Response>")
        elif info.protocol == "s3":
            xml = f"<Error><Code>{code}</Code><Message>{message}</Message><RequestId>faultproxy</RequestId></Error>"
        else:
            xml = (f"<ErrorResponse><Error><Type>{'Sender' if status < 500 else 'Receiver'}</Type><Code>{code}</Code>"
                   f"<Message>{message}</Message></Error><RequestId>faultproxy</RequestId></ErrorResponse>")
        return [("Content-Type", "text/xml"), ("x-amzn-RequestId", "faultproxy")], xml.encode()

    def _handler_class(self) -> type[BaseHTTPRequestHandler]:
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "buldoz-faultproxy"

            def log_message(self, fmt: str, *args: Any) -> None:  # quiet
                return

            def _body(self) -> bytes:
                if "chunked" in (self.headers.get("Transfer-Encoding", "") or "").lower():
                    chunks = []
                    while True:
                        size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                        if size == 0:
                            self.rfile.readline()
                            break
                        chunks.append(self.rfile.read(size))
                        self.rfile.readline()
                    return b"".join(chunks)
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def _send(self, status: int, headers: list[tuple[str, str]], data: bytes) -> None:
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            def _reset(self) -> None:
                # SO_LINGER 0 then close: the peer gets a TCP RST, not a clean FIN.
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                self.close_connection = True

            def _control(self, body: bytes) -> None:
                path = urlsplit(self.path).path[len(CONTROL_PREFIX):]
                doc = json.loads(body or b"{}") if body else {}
                if path == "/rules" and self.command == "POST":
                    out: Any = {"id": proxy.add(doc)}
                elif path == "/rules" and self.command == "GET":
                    out = proxy.rules()
                elif path == "/rules" and self.command == "DELETE":
                    proxy.clear()
                    out = {}
                elif path == "/release" and self.command == "POST":
                    proxy.release(doc.get("id"))
                    out = {}
                elif path == "/log" and self.command == "GET":
                    query = parse_qs(urlsplit(self.path).query)
                    out = proxy.log(int((query.get("since") or ["0"])[0]))
                elif path == "/wait" and self.command == "POST":
                    out = proxy.wait(float(doc.get("timeout", 30)))
                else:
                    self._send(404, [("Content-Type", "application/json")], b'{"error": "unknown control path"}')
                    return
                self._send(200, [("Content-Type", "application/json")], json.dumps(out).encode())

            def _proxy(self) -> None:
                body = self._body()
                if self.path.startswith(CONTROL_PREFIX):
                    try:
                        self._control(body)
                    except (ValueError, KeyError) as exc:
                        self._send(400, [("Content-Type", "application/json")],
                                   json.dumps({"error": str(exc)}).encode())
                    return
                info = RequestInfo(self.command, self.path, self.headers, body)
                rule = proxy._pick(info)
                kind = rule.fault["kind"] if rule else None
                fault = rule.fault if rule else {}
                entry: dict[str, Any] = {"method": self.command, "path": self.path, "service": info.service,
                                         "action": info.action, "region": info.region,
                                         "rule": rule.id if rule else None, "fault": kind}
                if info.service == "cloudcontrolapi":
                    entry["request_token"] = info.json_body().get("RequestToken", "")
                    entry["client_token"] = info.json_body().get("ClientToken", "")
                try:
                    if kind == "delay":
                        time.sleep(float(fault.get("seconds", 1.0)))
                    if kind == "hold" and fault.get("when", "after") == "before":
                        proxy._event(kind="hold", rule=rule.id, when="before", action=info.action)
                        rule.released.wait()
                    if kind == "reset" and not fault.get("forward"):
                        entry["status"] = "reset"
                        self._reset()
                        return
                    if kind == "error" and not fault.get("forward"):
                        status = int(fault.get("status", 500))
                        code = fault.get("code") or _DEFAULT_CODES[info.protocol].get(status, "InternalError")
                        headers, data = proxy._error_body(info, status, code, fault.get("message", "injected"))
                        entry["status"] = status
                        self._send(status, headers, data)
                        return
                    status, headers, data = proxy._forward(self.command, self.path, self.headers, body)
                    entry["upstream_status"] = status
                    if kind == "lro":
                        data, token = proxy._lro_rewrite(rule, info, status, data)
                        entry["request_token"] = entry.get("request_token") or token
                    elif info.service == "cloudcontrolapi" and not entry.get("request_token"):
                        try:
                            entry["request_token"] = json.loads(data).get("ProgressEvent", {}).get("RequestToken", "")
                        except ValueError:
                            pass
                    if kind == "hold" and fault.get("when", "after") == "after":
                        proxy._event(kind="hold", rule=rule.id, when="after", action=info.action)
                        rule.released.wait()
                    if kind == "reset":  # forward: the upstream applied it, the answer is lost
                        entry["status"] = "reset"
                        self._reset()
                        return
                    if kind == "error":  # forward: applied upstream, error to the client
                        status = int(fault.get("status", 500))
                        code = fault.get("code") or _DEFAULT_CODES[info.protocol].get(status, "InternalError")
                        headers, data = proxy._error_body(info, status, code, fault.get("message", "injected"))
                    entry["status"] = status
                    self._send(status, headers, data)
                except (BrokenPipeError, ConnectionResetError):
                    entry["status"] = "client_gone"
                    self.close_connection = True
                finally:
                    proxy._record(**entry)

            do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = _proxy  # noqa: N815

        return Handler
