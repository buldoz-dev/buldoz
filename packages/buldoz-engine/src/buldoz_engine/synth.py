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

Deno runtime (an entry ending in ``.ts``, ``.mts``, ``.js`` or ``.mjs``; 06 §
Process model, Deno; 12 § A1)
-----------------------------------------------------------------------------
- Deno cannot use an inherited socket descriptor: the channel is two pipes
  (engine → program, program → engine), inherited (``pass_fds``) and named
  by ``BULDOZ_SYNTH_IN`` / ``BULDOZ_SYNTH_OUT`` as ``/dev/fd/<n>`` paths the
  runtime opens; framing and protocol are unchanged.
- Command: ``<deno> run`` + ``deno_flags()`` + ``--preload
  @buldoz-dev/buldoz/synth <entry>`` (the program's ``deno.json`` maps the
  package). ``<deno>``: ``BULDOZ_DENO`` from the engine's environment, else
  ``deno`` on ``PATH``; missing → ``RuntimeNotFound``.
- Environment: ``LANG``, ``LC_*``, ``PATH``, ``DENO_DIR`` (the engine's, else
  Deno's default cache dir), ``DENO_NO_UPDATE_CHECK=1``, ``NO_COLOR=1``,
  ``BULDOZ_SYNTH_TMP`` and the two channel paths.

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
import select as _select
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
from buldoz_core.ir import ir_schema, validate_ir

from . import perf
from .environment import NETWORK_VARS, select
from .functions import semantic_hash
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


DENO_SUFFIXES = (".ts", ".mts", ".js", ".mjs")
DENO_SYNTH_MODULE = "@buldoz-dev/buldoz/synth"
DENO_ENV_ALLOWED = ("BULDOZ_SYNTH_IN", "BULDOZ_SYNTH_OUT", "BULDOZ_SYNTH_TMP", "BULDOZ_SYNTH_TRACEBACK")


def runtime_of(entry: str | Path) -> str:
    """``deno`` for a TypeScript/JavaScript entry, ``python`` otherwise (12 § A1)."""
    return "deno" if str(entry).endswith(DENO_SUFFIXES) else "python"


def deno_flags(*, root: Path, tmp: str, reads: list[str], channel_in: str, channel_out: str) -> list[str]:
    """The Deno sandbox of synth (06 § Sandbox, Deno): no network, processes,
    FFI or system information; reads of the program root, the synth temp dir,
    the registry bundles and the channel's input; writes to the temp dir and
    the channel's output; only the synth variables of the environment.
    ``--cached-only``: dependencies come from ``DENO_DIR``, never downloaded
    during synth. ``--no-lock``: no ``deno.lock`` written into the project.
    ``--seed=1``: ``Math.random`` and ``crypto.getRandomValues`` repeat (06 §
    Determinism)."""
    read = [str(root), tmp, *reads, channel_in]
    write = [tmp, channel_out]
    for path in read + write:
        if "," in path:  # Deno's permission lists are comma-separated, with no escape
            raise SynthError("InvalidArgs", f"a path with a comma cannot be given to Deno: {path}")
    return ["--quiet", "--no-prompt", "--cached-only", "--no-lock", "--seed=1",
            "--deny-net", "--deny-run", "--deny-ffi", "--deny-sys",
            f"--allow-read={','.join(read)}", f"--allow-write={','.join(write)}",
            f"--allow-env={','.join(DENO_ENV_ALLOWED)}"]


def _deno_executable() -> str:
    explicit = os.environ.get("BULDOZ_DENO")
    found = explicit or shutil.which("deno")
    if not found or not os.access(found, os.X_OK):
        raise SynthError("RuntimeNotFound", f"deno not found ({'BULDOZ_DENO=' + explicit if explicit else 'PATH'}): "
                         "install Deno 2.9+ or set BULDOZ_DENO (12 § A1)")
    return found


def _deno_dir() -> str:
    if os.environ.get("DENO_DIR"):
        return os.environ["DENO_DIR"]
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(cache, "deno")


class _PipeChannel:
    """The Deno channel (two pipes) with the socket methods the host uses."""

    def __init__(self, read_fd: int, write_fd: int):
        self.read_fd, self.write_fd, self.timeout = read_fd, write_fd, None

    def settimeout(self, timeout: float | None) -> None:
        self.timeout = timeout

    def recv(self, n: int) -> bytes:
        ready, _, _ = _select.select([self.read_fd], [], [], self.timeout)
        if not ready:
            raise TimeoutError
        return os.read(self.read_fd, n)

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(self.write_fd, view):]

    def close(self) -> None:
        for fd in (self.read_fd, self.write_fd):
            try:
                os.close(fd)
            except OSError:
                pass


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
                 deadline: float, env: dict[str, str], runtime: str = "python"):
        self.hello, self.resolver, self.lock, self.mode = hello, resolver, lock, mode
        self.root, self.deadline, self.env, self.runtime = root, deadline, env, runtime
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
        if kind.startswith("fn:"):
            return self._function(kind, params)
        kind = kind if kind.startswith("lookup:") else f"lookup:{kind}"
        backend = params["backend"]
        args = params.get("args", {})
        return self._locked(kind, self._identity(backend), args, params.get("origin"),
                            lambda: self.resolver.lookup(kind, backend, args))

    def _function(self, kind: str, params: dict[str, Any]) -> dict[str, Any]:
        """20 § Synth-time results: a function result the program inspects,
        lock-pinned under ``fn:<pinned ref>`` with no backend (functions are
        instance-independent) and ``args: {"args": [...]}``. Strict mode
        answers from the lock or fails ``LockMiss`` before anything starts;
        resolve mode evaluates a miss once — built-ins in the engine,
        provider functions through their provider — and writes the entry."""
        from .function_entries import BUILTIN_NS, FN_REF

        ref = kind[len("fn:"):]
        if not FN_REF.fullmatch(ref):
            raise _RpcError("InvalidArgs", f"{kind}: not a function ref (<ns>::<name>[@<v>], 20)")
        if (ref.split("::", 1)[0] == BUILTIN_NS) != ("@" in ref):  # one key per call: the ref as the IR pins it
            raise _RpcError("InvalidArgs", f"{kind}: a built-in ref carries its version (@<v>), a provider "
                                           "function's none (20 § Function refs)")
        if params.get("backend") is not None:
            raise _RpcError("InvalidArgs", f"{kind}: a function call takes no backend (20 § Synth-time results)")
        args = params.get("args")
        if not isinstance(args, Mapping) or set(args) != {"args"} or not isinstance(args["args"], list):
            raise _RpcError("InvalidArgs", f'{kind}: args must be {{"args": [ … ]}} (20 § Synth-time results)')

        def resolve():
            from .resolver import Resolved

            resolved = self.resolver.call_function(ref, list(args["args"]))
            value = resolved.value if isinstance(resolved, Resolved) else resolved
            if _has_tag(value):  # the lock's values hold no tagged object but secret refs
                raise ResolveFailed(f"{ref}: a result holding a \"$t\" key cannot be locked; inspect it with "
                                    "cel() at apply instead")
            return Resolved(value)

        return self._locked(kind, None, {"args": list(args["args"])}, params.get("origin"), resolve)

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
        if self.runtime == "deno":
            _check_data_source_ts(source_file, text, name)
        else:
            _check_data_source(source_file, text, name)
        source = {"module": name, "hash": digest_bytes(text)}
        return self._locked(f"data:{name}", None, args, params.get("origin"),
                            lambda: self._run_datasource(name, args, source_file), source=source)

    def _module_file(self, module: str) -> Path:
        base = self.root.joinpath(*module.split("."))
        candidates = ([base.with_suffix(suffix) for suffix in DENO_SUFFIXES] if self.runtime == "deno"
                      else [base.with_suffix(".py"), base / "__init__.py"])
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        raise _RpcError("InvalidArgs", f"data source module {module!r} not found under {self.root}")

    def _worker_command(self) -> list[str]:
        """The data-source worker of the program's runtime (06 § User data
        sources): outside the sandbox, network allowed. The Deno worker has
        unrestricted reads and environment, like the Python one — the guard
        is what the engine puts in its environment, not Deno's flags."""
        if self.runtime == "deno":
            worker = Path(__file__).with_name("datasource_worker.ts")
            # the worker file is outside the program: the program's config must be named
            # for its import map to resolve `@buldoz-dev/buldoz` in the user's module
            config = next((["--config", str(self.root / name)] for name in ("deno.json", "deno.jsonc")
                           if (self.root / name).is_file()), [])
            return [_deno_executable(), "run", "--quiet", "--no-prompt", "--cached-only", "--no-lock",
                    *config, "--allow-read", "--allow-net", "--allow-env", str(worker)]
        return [sys.executable, "-P", "-s", "-m", "buldoz_engine.datasource_worker"]

    def _run_datasource(self, name: str, args: Any, source_file: Path):
        from .resolver import Resolved

        env = {**self.env, **select(NETWORK_VARS), **self.resolver.datasource_env()}
        env = {k: v for k, v in env.items() if not k.startswith("BULDOZ_SYNTH_")}  # the channel is synth's
        remaining = max(1.0, self.deadline - time.monotonic())
        try:
            proc = subprocess.run(
                self._worker_command(),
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


def _has_tag(value: Any) -> bool:
    """A ``$t`` key at any depth (the lock's values hold none but secret refs)."""
    if isinstance(value, Mapping):
        return "$t" in value or any(_has_tag(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_tag(v) for v in value)
    return False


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
                       root=root, deadline=deadline, env=child_env, runtime=runtime_of(entry))

    parent_sock: Any
    if runtime_of(entry) == "deno":
        parent_sock, child_fds, argv = _deno_launch(entry, root, tmp, hello, child_env, command)
    else:
        parent_sock, child_sock = socket.socketpair()
        child_fds = (child_sock.detach(),)  # closed below, by number
        child_env["BULDOZ_SYNTH_FD"] = str(child_fds[0])
        argv = (command or [sys.executable, "-P", "-s", "-m", "buldoz.synth"]) + [str(entry)]
    try:
        proc = subprocess.Popen(argv, cwd=root, env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, pass_fds=child_fds)
    except OSError as exc:
        parent_sock.close()
        raise SynthError("RuntimeNotFound", f"cannot start {argv[0]}: {exc}") from None
    finally:
        for fd in child_fds:  # the child's copies: EOF reaches the engine when the child exits
            os.close(fd)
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


def _deno_launch(entry: Path, root: Path, tmp: str, hello: dict[str, Any], child_env: dict[str, str],
                 command: list[str] | None) -> tuple[_PipeChannel, tuple[int, int], list[str]]:
    """The Deno synth process (06 § Process model, Deno): the channel's two
    pipes, the child's ends of them, and the command line."""
    head = command or [_deno_executable(), "run"]
    reads = sorted({str(spec["path"]) for spec in (hello.get("registries") or {}).values()
                    if isinstance(spec, Mapping) and spec.get("path")})
    to_child_r, to_child_w = os.pipe()  # engine -> program
    from_child_r, from_child_w = os.pipe()  # program -> engine
    for fd in (to_child_w, from_child_r):
        os.set_inheritable(fd, False)
    channel_in, channel_out = f"/dev/fd/{to_child_r}", f"/dev/fd/{from_child_w}"
    try:
        flags = deno_flags(root=root, tmp=tmp, reads=reads, channel_in=channel_in, channel_out=channel_out)
    except SynthError:
        for fd in (to_child_r, to_child_w, from_child_r, from_child_w):
            os.close(fd)
        raise
    for name in [k for k in child_env if k.startswith("PYTHON")]:
        del child_env[name]
    child_env.update({"DENO_DIR": _deno_dir(), "DENO_NO_UPDATE_CHECK": "1", "NO_COLOR": "1",
                      "BULDOZ_SYNTH_IN": channel_in, "BULDOZ_SYNTH_OUT": channel_out})
    argv = [*head, *flags, "--preload", DENO_SYNTH_MODULE, str(entry)]
    return _PipeChannel(from_child_r, to_child_w), (to_child_r, from_child_w), argv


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


def _check_data_source_ts(path: Path, text: bytes, name: str) -> None:
    """The Deno front-end's registered form (06 § User data sources ◆, the
    Deno paragraph): ``export const <f> = dataSource("<f>", …)`` (also
    ``b.dataSource`` / ``buldoz.dataSource``) at the top level of the
    module's file. Read statically, before any of it runs; the worker checks
    the marker again on the imported export."""
    function = name.split(":", 1)[1]
    try:
        source = text.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _RpcError("InvalidArgs", f"data source module {path.name} is not UTF-8: {exc}") from None
    escaped = re.escape(function)
    pattern = (rf"^export\s+(?:const|let|var)\s+{escaped}\s*(?::(?:=>|[^=\n])*)?=\s*(?:[\w$]+\s*\.\s*)?"
               rf"dataSource\s*\(\s*[\"'`]{escaped}[\"'`]\s*,")
    if re.search(pattern, source, re.M):
        return
    raise _RpcError("InvalidArgs", f"{name} is not a data source: declare it at the top level of "
                                   f'{path.name} as export const {function} = dataSource("{function}", …)')
