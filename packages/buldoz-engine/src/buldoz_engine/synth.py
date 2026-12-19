"""Synth host: runs the program in a subprocess and serves its requests
(docs/specs/m0/06-synth-rpc.md, docs/plan/step6-frontend.md).

    result = run_synth(Path("main.py"), hello={...}, resolver=r, lock=LockFile.load("buldoz.lock"))

Process
-------
- A ``socketpair``; the child's end is inherited (``pass_fds``) and named by
  ``BULDOZ_SYNTH_FD`` (the runtime defaults to fd 3 when unset). No
  ``preexec_fn``: it is not thread-safe.
- Command: ``python -P -s -m buldoz.synth <entry>``. Not ``-I``: ``-I``
  implies ``-E``, which ignores ``PYTHONHASHSEED`` and would break the
  determinism rule of 06. ``-s`` (no user site) and ``-P`` (no unsafe path
  entry) keep the rest of ``-I``; the environment is scrubbed here instead.
- Environment: ``LANG``, ``LC_*``, ``PATH`` from the engine (no other
  ``PYTHON*`` or ``BULDOZ_*`` variable: never ``BULDOZ_PASSPHRASE``), plus
  ``PYTHONHASHSEED=0``, ``BULDOZ_SYNTH_FD`` and ``BULDOZ_SYNTH_TMP`` (a
  fresh temp dir, the only writable place; removed when the synth ends,
  kept with ``BULDOZ_SYNTH_KEEP_TMP=1`` in the engine's environment, for
  debugging — ◆ DX audit E7). The data-source worker gets the
  same plus the proxy and CA variables (``environment.NETWORK_VARS``) and
  the resolver's resolve-phase credentials.
- Wall-clock ``timeout`` (default 120 s): the child is killed.

Protocol details settled here
-----------------------------
- Only the child sends requests; each is answered in order.
- ``hello`` must come first; the answer is ``hello`` plus ``mode``.
- Lock-backed answers (``lookup``, ``inventory``, ``data``) carry
  ``lock_key`` besides ``value``: the front-end needs the keys to compute the
  IR's ``lock_hash`` (``sha256(JCS({lock_key: value}))``).
- ``lookup.kind`` may be given with or without its ``lookup:`` prefix.
- ``backend`` (lookup, inventory) is the IR backend instance
  ``{"kind", "config"}`` (an ``id`` key is ignored); the lock records only
  ``kind`` + the kind's ``identity_config`` fields of ``config``.
- An optional ``origin`` param (``{file, line}``) is echoed in ``LockMiss``.
- ``emit`` is validated with ``validate_ir`` and cross-checked against what
  this host answered: ``lock_hash`` over the consumed entries, ``stack_reads``
  and ``known_reads`` equal to the answers given (``value_hash`` =
  ``sha256(JCS(value))``, of the handle for sensitive stack reads). Any
  mismatch is an ``InvalidIR`` error carrying the diagnostics.
- Success = ``emit`` accepted **and** exit code 0. The lock file is saved
  (resolve mode only) on success only.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from buldoz_core.hashing import digest, digest_bytes
from buldoz_core.ir import ir_schema, semantic_hash, validate_ir

from . import perf
from .environment import NETWORK_VARS, select
from .lock import LockFile, LockMiss, SensitiveValue
from .resolver import ResolveFailed, Resolver

__all__ = ["SYNTH_VERSION", "SynthError", "SynthResult", "run_synth"]

SYNTH_VERSION = "0.1"
_MAX_FRAME = 64 * 1024 * 1024


class SynthError(Exception):
    """Synth failed. ``code``: an 06 error code (``LockMiss``, ``LookupFailed``,
    ``InvalidArgs``, ``Timeout``, ``InvalidIR``) or ``NoEmit`` /
    ``ProgramFailed``."""

    def __init__(self, code: str, message: str, *, data: Any = None, stdout: str = "", stderr: str = "",
                 logs: list[dict[str, Any]] | None = None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.data = code, message, data
        self.stdout, self.stderr, self.logs = stdout, stderr, logs or []


@dataclass
class SynthResult:
    ir: dict[str, Any]
    ir_hash: str  # semantic hash (01)
    lock_hash: str
    consumed: list[str]
    stack_reads: list[dict[str, Any]]
    known_reads: list[dict[str, Any]]
    logs: list[dict[str, Any]] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    lock_written: bool = False


class _RpcError(Exception):
    def __init__(self, code: str, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.data = code, data


# ---------------------------------------------------------------------------- framing


def _recv_exact(sock: socket.socket, n: int) -> bytes | None:
    chunks, got = [], 0
    while got < n:
        chunk = sock.recv(n - got)
        if not chunk:
            return None
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def _recv_frame(sock: socket.socket) -> dict[str, Any] | None:
    header = _recv_exact(sock, 4)
    if header is None:
        return None
    (length,) = struct.unpack(">I", header)
    if length > _MAX_FRAME:
        raise _RpcError("InvalidArgs", f"frame of {length} bytes")
    body = _recv_exact(sock, length)
    return None if body is None else json.loads(body)


def _send_frame(sock: socket.socket, message: dict[str, Any]) -> None:
    payload = json.dumps(message, ensure_ascii=False, allow_nan=False).encode("utf-8")
    sock.sendall(struct.pack(">I", len(payload)) + payload)


# ---------------------------------------------------------------------------- host


def _scrubbed_env(tmp: str, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = select(("LANG", "LC_*", "PATH"))
    env.update({"PYTHONHASHSEED": "0", "BULDOZ_SYNTH_TMP": tmp})
    env.update(extra or {})
    return env


class _Session:
    def __init__(self, *, hello: dict[str, Any], resolver: Resolver, lock: LockFile, mode: str, root: Path,
                 deadline: float, env: dict[str, str]):
        self.hello, self.resolver, self.lock, self.mode = hello, resolver, lock, mode
        self.root, self.deadline, self.env = root, deadline, env
        self.greeted = False
        self.consumed: dict[str, None] = {}  # ordered set
        self.stack_reads: list[dict[str, Any]] = []
        self.known_reads: list[dict[str, Any]] = []
        self.logs: list[dict[str, Any]] = []
        self.ir: dict[str, Any] | None = None
        self.ir_hash = ""
        self.last_error: _RpcError | None = None

    # ------------------------------------------------------------------ dispatch

    def handle(self, method: str, params: dict[str, Any]) -> Any:
        if not self.greeted and method != "hello":
            raise _RpcError("InvalidArgs", "hello must be the first request")
        if self.ir is not None and method != "log":
            raise _RpcError("InvalidArgs", f"{method} after emit")
        handler = getattr(self, f"_{method}", None)
        if handler is None:
            raise _RpcError("InvalidArgs", f"unknown method {method!r}")
        return handler(params)

    def _hello(self, params: dict[str, Any]) -> dict[str, Any]:
        self.greeted = True
        return {**self.hello, "mode": self.mode}

    def _log(self, params: dict[str, Any]) -> None:
        record = {"level": params.get("level", "info"), "message": str(params.get("message", "")),
                  "origin": params.get("origin")}
        if isinstance(params.get("code"), str):  # an error record's 12 § A7 code
            record["code"] = params["code"]
        self.logs.append(record)
        return None

    # ------------------------------------------------------------------ lock-backed

    def _identity(self, backend: Any) -> dict[str, Any]:
        if not isinstance(backend, Mapping) or not isinstance(backend.get("kind"), str):
            raise _RpcError("InvalidArgs", "backend must be an IR backend instance {kind, config}")
        config = backend.get("config", {k: v for k, v in backend.items() if k not in ("kind", "id")})
        fields = self.resolver.identity_config(backend["kind"])
        return {"kind": backend["kind"], **{f: config[f] for f in fields if f in config}}

    def _locked(self, kind: str, backend_identity: dict[str, Any] | None, args: Any, origin: Any,
                resolve, source: dict[str, str] | None = None) -> dict[str, Any]:
        from .lock import lock_key

        key = lock_key(kind, backend_identity, args, source["hash"] if source else None)
        entry = self.lock.get(key)
        if entry is None:
            if self.mode == "strict":
                miss = LockMiss(kind, key, origin)
                raise _RpcError("LockMiss", str(miss), {"kind": kind, "key": key, "origin": origin})
            try:
                resolved = resolve()
            except ResolveFailed as exc:
                raise _RpcError("LookupFailed", str(exc), {"raw": exc.raw}) from None
            try:
                self.lock.put(kind, backend_identity, args, resolved.value, source=source,
                              sensitive=resolved.sensitive)
            except SensitiveValue as exc:
                raise _RpcError("LookupFailed", str(exc)) from None
            entry = self.lock.get(key)
        self.consumed[key] = None
        return {"value": entry["value"], "lock_key": key}

    def _lookup(self, params: dict[str, Any]) -> dict[str, Any]:
        kind = params["kind"]
        kind = kind if kind.startswith("lookup:") else f"lookup:{kind}"
        backend = params["backend"]
        args = params.get("args", {})
        return self._locked(kind, self._identity(backend), args, params.get("origin"),
                            lambda: self.resolver.lookup(kind, backend, args))

    def _inventory(self, params: dict[str, Any]) -> dict[str, Any]:
        type_ref, backend = params["type"], params["backend"]
        filter_ = params.get("filter") or {}
        return self._locked(f"inventory:{type_ref}", self._identity(backend), filter_, params.get("origin"),
                            lambda: self.resolver.inventory(backend, type_ref, filter_))

    def _data(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params["name"]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*", name):
            raise _RpcError("InvalidArgs", f"data source name must be module:function, got {name!r}")
        args = params.get("args", {})
        source_file = self._module_file(name.split(":", 1)[0])
        text = source_file.read_bytes()
        _check_data_source(source_file, text, name)
        source = {"module": name, "hash": digest_bytes(text)}
        return self._locked(f"data:{name}", None, args, params.get("origin"),
                            lambda: self._run_datasource(name, args, source_file), source=source)

    def _module_file(self, module: str) -> Path:
        base = self.root.joinpath(*module.split("."))
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                return candidate
        raise _RpcError("InvalidArgs", f"data source module {module!r} not found under {self.root}")

    def _run_datasource(self, name: str, args: Any, source_file: Path):
        from .resolver import Resolved

        env = {**self.env, **select(NETWORK_VARS), **self.resolver.datasource_env()}
        remaining = max(1.0, self.deadline - time.monotonic())
        try:
            proc = subprocess.run(
                [sys.executable, "-P", "-s", "-m", "buldoz_engine.datasource_worker"],
                input=json.dumps({"root": str(self.root), "name": name, "file": str(source_file), "args": args}),
                capture_output=True, text=True, env=env, cwd=self.root, timeout=remaining,
            )
        except subprocess.TimeoutExpired:
            raise ResolveFailed(f"data source {name} timed out") from None
        try:
            reply = json.loads(proc.stdout)
        except ValueError:
            raise ResolveFailed(f"data source {name} crashed", raw={"stderr": proc.stderr[-2000:]}) from None
        if "error" in reply:
            raise ResolveFailed(f"data source {name}: {reply['error']['type']}: {reply['error']['message']}",
                                raw=reply["error"])
        return Resolved(reply["value"])

    # ------------------------------------------------------------------ not locked

    def _secret(self, params: dict[str, Any]) -> dict[str, Any]:
        ref = params["ref"]
        pattern = ir_schema()["$defs"]["secret_ref"]["pattern"]
        if not isinstance(ref, str) or not re.match(pattern, ref):
            raise _RpcError("InvalidArgs", f"not a secret ref: {ref!r}")
        if not self.resolver.secret_exists(ref):
            raise _RpcError("LookupFailed", f"secret {ref} does not exist")
        return {"handle": {"$t": "secret", "ref": ref}}

    def _stack_read(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            result = self.resolver.stack_read(params)
        except ResolveFailed as exc:
            raise _RpcError("LookupFailed", str(exc), {"raw": exc.raw}) from None
        read = {"stack": params["stack"]}
        if "export" in params:
            read["export"] = params["export"]
        else:
            read.update(address=params["address"], path=params.get("path", []))
        read["value_hash"] = digest(result["value"] if "value" in result else result.get("handle"))
        self.stack_reads.append(read)
        return result

    def _known(self, params: dict[str, Any]) -> dict[str, Any]:
        result = self.resolver.known(params)
        if "value" in result:
            address = params["address"] if "address" in params else params["node"]["address"]
            self.known_reads.append({"address": address, "path": params.get("path", []),
                                     "value_hash": digest(result["value"])})
        return result

    # ------------------------------------------------------------------ emit

    def _emit(self, params: dict[str, Any]) -> dict[str, Any]:
        ir = params["ir"]
        with perf.phase("validate_ir"):
            diagnostics = [
                {"code": d.code, "message": d.message, "path": list(d.path)} for d in validate_ir(ir)
            ]
        if not diagnostics:
            diagnostics += self._cross_check(ir)
        if diagnostics:
            raise _RpcError("InvalidIR", f"{len(diagnostics)} IR diagnostic(s)", diagnostics)
        self.ir = ir
        self.ir_hash = semantic_hash(ir)
        return {"ir_hash": self.ir_hash}

    def _cross_check(self, ir: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        expected = self.lock.lock_hash(self.consumed)
        if ir.get("lock_hash") != expected:
            out.append({"code": "synth.lock_hash_mismatch", "path": ["lock_hash"],
                        "message": f"lock_hash {ir.get('lock_hash')} != {expected} (consumed lock entries)"})

        def same(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> bool:
            return sorted(digest(x) for x in a) == sorted(digest(x) for x in b)

        if not same(ir.get("stack_reads", []), self.stack_reads):
            out.append({"code": "synth.stack_reads_mismatch", "path": ["stack_reads"],
                        "message": "stack_reads differ from the stack_read answers given"})
        if not same(ir.get("known_reads", []), self.known_reads):
            out.append({"code": "synth.known_reads_mismatch", "path": ["known_reads"],
                        "message": "known_reads differ from the known answers given"})
        return out


def run_synth(
    entry: str | Path,
    *,
    hello: dict[str, Any],
    resolver: Resolver,
    lock: LockFile,
    mode: str = "resolve",
    timeout: float = 120.0,
    cwd: str | Path | None = None,
    command: list[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> SynthResult:
    """Run one synth. ``command`` replaces the default Python runtime command
    (``entry`` is appended). Raises ``SynthError``."""
    if mode not in ("resolve", "strict"):
        raise ValueError(f"mode must be resolve or strict, got {mode!r}")
    entry = Path(entry).resolve()
    root = Path(cwd).resolve() if cwd else entry.parent
    deadline = time.monotonic() + timeout
    tmp = tempfile.mkdtemp(prefix="buldoz-synth-")
    try:
        return _run_synth(entry, root, tmp, deadline, hello=hello, resolver=resolver, lock=lock, mode=mode,
                          timeout=timeout, command=command, env=env)
    finally:
        # ◆ (review of 12-18, DX audit E7): every run left its temp dir behind
        if os.environ.get("BULDOZ_SYNTH_KEEP_TMP") != "1":
            shutil.rmtree(tmp, ignore_errors=True)


def _run_synth(entry: Path, root: Path, tmp: str, deadline: float, *, hello: dict[str, Any], resolver: Resolver,
               lock: LockFile, mode: str, timeout: float, command: list[str] | None,
               env: Mapping[str, str] | None) -> SynthResult:
    child_env = _scrubbed_env(tmp, env)
    session = _Session(hello={"synth_version": SYNTH_VERSION, **hello}, resolver=resolver, lock=lock, mode=mode,
                       root=root, deadline=deadline, env=child_env)

    parent_sock, child_sock = socket.socketpair()
    child_fd = child_sock.fileno()
    child_env["BULDOZ_SYNTH_FD"] = str(child_fd)

    argv = (command or [sys.executable, "-P", "-s", "-m", "buldoz.synth"]) + [str(entry)]
    proc = subprocess.Popen(argv, cwd=root, env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, pass_fds=(child_fd,))
    child_sock.close()
    out: dict[str, bytes] = {}
    readers = [threading.Thread(target=lambda n=n, s=s: out.__setitem__(n, s.read()), daemon=True)
               for n, s in (("stdout", proc.stdout), ("stderr", proc.stderr))]
    for r in readers:
        r.start()

    def fail(code: str, message: str, data: Any = None) -> SynthError:
        for r in readers:
            r.join(timeout=2)
        return SynthError(code, message, data=data, logs=session.logs,
                          stdout=out.get("stdout", b"").decode("utf-8", "replace"),
                          stderr=out.get("stderr", b"").decode("utf-8", "replace"))

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            parent_sock.settimeout(remaining)
            try:
                request = _recv_frame(parent_sock)
            except TimeoutError:
                raise TimeoutError from None
            if request is None:
                break
            reply: dict[str, Any] = {"id": request.get("id")}
            try:
                reply["result"] = session.handle(str(request.get("method")), request.get("params") or {})
            except _RpcError as exc:
                session.last_error = exc
                reply["error"] = {"code": exc.code, "message": str(exc), "data": exc.data}
            except (KeyError, TypeError, ValueError) as exc:
                session.last_error = _RpcError("InvalidArgs", f"{type(exc).__name__}: {exc}")
                reply["error"] = {"code": "InvalidArgs", "message": str(session.last_error), "data": None}
            _send_frame(parent_sock, reply)
        proc.wait(timeout=max(0.1, deadline - time.monotonic()))
    except (TimeoutError, subprocess.TimeoutExpired):
        proc.kill()
        proc.wait()
        raise fail("Timeout", f"synth exceeded {timeout:g} s and was killed") from None
    finally:
        parent_sock.close()

    for r in readers:
        r.join(timeout=5)
    if session.ir is not None and proc.returncode == 0:
        written = lock.save() if mode == "resolve" and lock.path is not None and lock.changed else False
        return SynthResult(
            ir=session.ir, ir_hash=session.ir_hash, lock_hash=lock.lock_hash(session.consumed),
            consumed=list(session.consumed), stack_reads=session.stack_reads, known_reads=session.known_reads,
            logs=session.logs, stdout=out.get("stdout", b"").decode("utf-8", "replace"),
            stderr=out.get("stderr", b"").decode("utf-8", "replace"), lock_written=written,
        )
    if session.last_error is not None and session.ir is None:
        raise fail(session.last_error.code, str(session.last_error), session.last_error.data)
    if session.ir is None and proc.returncode == 0:
        raise fail("NoEmit", "the program exited 0 without emitting an IR")
    raise fail("ProgramFailed", f"the program exited with code {proc.returncode}",
               {"returncode": proc.returncode})


def _check_data_source(path: Path, text: bytes, name: str) -> None:
    """Only a registered data source may run in the worker (06 § User data
    sources ◆): ``name``'s function must be defined at the top level of the
    module's file with a ``data_source`` decorator (``@data_source``,
    ``@buldoz.data_source``, called or not). Read statically, before
    anything of the module runs; the worker checks the decorator's marker
    again on the imported function."""
    function = name.split(":", 1)[1]
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as exc:
        raise _RpcError("InvalidArgs", f"data source module {path.name} does not parse: {exc}") from None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == function:
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if (isinstance(target, ast.Name) and target.id == "data_source") or (
                        isinstance(target, ast.Attribute) and target.attr == "data_source"):
                    return
    raise _RpcError("InvalidArgs", f"{name} is not a data source: decorate a top-level function of "
                                   f"{path.name} with @buldoz.data_source")
