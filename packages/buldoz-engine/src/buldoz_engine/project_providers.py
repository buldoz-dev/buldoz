"""Project providers in the engine (19, PP1): the code fingerprint, the
bundle generated at resolve, and the lock's ``providers``/``registries``
entries.

A ``[providers] <kind> = { project = "…" }`` entry is resolved here, from
``Project.providers()`` (config.py):

- the **fingerprint** pins the declared code (the canonical source manifest
  of U8 over the boundary and the ``code`` dirs), the project lockfile, the
  runtime and the SDK (19 § Fingerprint and lock);
- on a cache miss the engine starts the **worker** once, reads the compiled
  entries from ``Describe`` (``TypeInfo.entry``, 05 § describe), validates
  them and writes an ordinary bundle whose manifest ``version`` is the
  fingerprint, cached in ``~/.cache/buldoz/registry/<root>/``
  (11 § Pinning and distribution);
- resolve mode pins ``providers.<kind>`` (project shape) and
  ``registries.<kind>`` in ``buldoz.lock``; strict mode (``--locked``)
  refuses a mismatch **before any worker process starts** (a lost bundle
  cache is rebuilt from the code whose fingerprint matches the lock: that
  code is the reviewed code).

PP4 adds the SDK built-ins (``project = "buldoz:command"``, 19 §
bdz.Command): the boundary is the built-in's package in the installed
provider SDK — fingerprinted like a directory, its paths written
``buldoz:<name>/<file>`` in the manifest — and the worker's declaration names
the built-in (the host imports it) with the allowances it implies.

PP5 adds Deno project providers (``runtime = "deno"``, 19 § The worker):
the runtime is ``deno <version>`` (``deno --version``, the one binary the
worker runs on), the SDK ``@buldoz-dev/buldoz <version>`` (the project's
``deno.json`` maps it), the dependencies ``deno.lock``; the worker is
``deno run <flags> @buldoz-dev/buldoz/provider-host`` (``deno_command``):
the provider process itself, speaking the wire protocol natively, inside
Deno's sandbox whose permission flags come from ``allow`` (``deno_flags``).
Its socket and temp dir live in a fresh directory per launch
(``WORKER_DIR`` in the command, ``worker_launch``).

PP2 adds the state side (19 § State): ``upgrade_rows`` brings the rows a
project type recorded with an older ``schema_version`` to the declared one
through the worker's ``UpgradeResourceState``, before observe and plan, and
refuses a row newer than the code.

Everything here is lazy: a project without ``project =`` entries never
imports this module (perf: `bdz --help`, plan_noop budgets).
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import tempfile
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

__all__ = ["DENO_HOST_MODULE", "HOST_VARIABLES", "WORKER_DIR", "StateNewerThanCode", "cache_root", "cached_bundle",
           "deno_command", "deno_config", "deno_executable", "deno_flags", "ensure_bundle", "lock_entry",
           "source_manifest", "upgrade_rows", "worker_launch", "worker_output", "write_declaration"]

# 19 § Fingerprint and lock: what the canonical source manifest excludes.
_EXCLUDED_DIRS = ("__pycache__", "node_modules")
# 19 § Import boundary: the engine hashes the project lockfile, not the
# installed environment (the stated limitation).
_LOCKFILES = ("uv.lock", "deno.lock", "package-lock.json")
_DENO_LOCKFILES = ("deno.lock", "package-lock.json")
# 19 § The worker (PP5): the package serving a Deno worker, as the project's deno.json maps it.
DENO_SDK = "@buldoz-dev/buldoz"
DENO_HOST_MODULE = f"{DENO_SDK}/provider-host"
# The go-plugin variables the Deno host reads (then deletes and stops being able to read).
HOST_VARIABLES = ("TF_PLUGIN_MAGIC_COOKIE", "PLUGIN_PROTOCOL_VERSIONS", "PLUGIN_CLIENT_CERT")
# Stands, in a Deno worker's command and environment, for the directory of one
# launch: its socket (``plugin.sock``) and temp dir (``tmp``) — Deno grants
# exact socket paths only, and each launch needs its own (``worker_launch``).
WORKER_DIR = "{buldoz-worker}"


def _config_error(message: str) -> Exception:
    from .config import ConfigError

    return ConfigError(message)


# --------------------------------------------------------------------------- fingerprint


def source_manifest(root: Path, directories: Iterable[Path]) -> list[list[Any]]:
    """The canonical source manifest of U8, as 19 § Fingerprint and lock pins
    it: sorted ``[relative path, exec bit, sha256(content)]`` over every file
    under ``directories``, excluding directories named ``__pycache__``,
    ``node_modules`` or starting with ``.``, and ``*.pyc`` files. Paths are
    relative to the project ``root``; mtime, OS and checkout path play no
    part."""
    entries: list[list[Any]] = []
    for directory in directories:
        for dirpath, dirnames, filenames in os.walk(directory):
            dirnames[:] = sorted(d for d in dirnames if d not in _EXCLUDED_DIRS and not d.startswith("."))
            for name in filenames:
                if name.endswith(".pyc"):
                    continue
                file = Path(dirpath) / name
                entries.append([file.relative_to(root).as_posix(), bool(file.stat().st_mode & 0o100),
                                hashlib.sha256(file.read_bytes()).hexdigest()])
    return sorted(entries)


def _builtin(project: str) -> Any:
    """The SDK built-in a ``buldoz:<name>`` boundary names; None for a directory."""
    if not project.startswith("buldoz:"):
        return None
    from buldoz_provider.builtins import BuiltinError, builtin

    try:
        return builtin(project)
    except BuiltinError as exc:
        raise _config_error(f"[providers]: {exc}") from None


def builtin_manifest(project: str, directory: Path) -> list[list[Any]]:
    """The manifest entries of an SDK built-in's package (19 § bdz.Command,
    PP4): as ``source_manifest``, paths written ``buldoz:<name>/<relative
    path>`` (the package is not under the project root, and its place in
    the environment plays no part)."""
    return [[f"{project}/{rel}", bit, sha] for rel, bit, sha in source_manifest(directory, [directory])]


def _lockfile_hash(root: Path, runtime: str = "python") -> str | None:
    """Hash of the project lockfile bytes; None when the project has none. A
    Deno worker's dependencies are ``deno.lock``'s (else ``package-lock.json``'s)."""
    for name in (_DENO_LOCKFILES if runtime == "deno" else _LOCKFILES):
        file = root / name
        if file.is_file():
            return "sha256:" + hashlib.sha256(file.read_bytes()).hexdigest()
    return None


def _runtime_label() -> str:
    """The interpreter that runs the worker — the synth interpreter (19 § The
    worker): this process's."""
    return f"python {platform.python_version()}"


def _sdk_label() -> str:
    from importlib.metadata import version

    return f"buldoz-provider {version('buldoz-provider')}"


# --------------------------------------------------------------------------- Deno (PP5)


def deno_executable(kind: str) -> str:
    """The ``deno`` a Deno worker runs on: synth's (``BULDOZ_DENO``, else
    ``PATH``); missing → a configuration error naming the provider."""
    from .synth import SynthError, _deno_executable

    try:
        return _deno_executable()
    except SynthError as exc:
        raise _config_error(f"[providers] {kind}: {exc}") from None


_DENO_VERSIONS: dict[str, str] = {}


def _deno_runtime_label(kind: str, executable: str) -> str:
    """``deno <version>`` (19 § Fingerprint and lock: the runtime that runs
    the worker), from ``deno --version`` — the runtime binary, not the
    provider's code: no worker starts. Cached per executable."""
    import subprocess

    if executable not in _DENO_VERSIONS:
        try:
            out = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=30,
                                 env={"PATH": os.environ.get("PATH", ""), "NO_COLOR": "1",
                                      "DENO_NO_UPDATE_CHECK": "1"})
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise _config_error(f"[providers] {kind}: {executable} --version failed: {exc}") from None
        words = (out.stdout.splitlines() or [""])[0].split()
        if out.returncode != 0 or len(words) < 2 or words[0] != "deno":
            raise _config_error(f"[providers] {kind}: {executable} --version did not name a Deno version "
                                f"({(out.stdout or out.stderr).strip()[:200]!r})")
        _DENO_VERSIONS[executable] = f"deno {words[1]}"
    return _DENO_VERSIONS[executable]


def _strip_jsonc(text: str) -> str:
    """``deno.jsonc`` → JSON: comments and trailing commas removed (outside strings)."""
    out: list[str] = []
    i, n, in_string = 0, len(text), False
    while i < n:
        c = text[i]
        if in_string:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                in_string = False
        elif c == '"':
            in_string = True
            out.append(c)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        elif c == "," and text[i + 1:].lstrip()[:1] in ("}", "]"):
            pass  # a trailing comma
        else:
            out.append(c)
        i += 1
    return "".join(out)


def deno_config(kind: str, root: Path) -> tuple[Path, dict[str, Any]]:
    """The project's ``deno.json`` (or ``deno.jsonc``) and its content: the
    import map resolves ``@buldoz-dev/buldoz/provider-host`` (19 § The
    worker), as it resolves the synth runtime for a Deno program."""
    for name in ("deno.json", "deno.jsonc"):
        file = root / name
        if file.is_file():
            try:
                text = file.read_text("utf-8")
                return file, json.loads(_strip_jsonc(text) if name.endswith("c") else text)
            except (OSError, ValueError) as exc:
                raise _config_error(f"[providers] {kind}: cannot read {file}: {exc}") from None
    raise _config_error(f"[providers] {kind}: a Deno project provider needs the project's deno.json, mapping "
                        f"{DENO_SDK} in its imports (19 § The worker)")


def _deno_sdk_label(kind: str, config_file: Path, config: Mapping[str, Any]) -> str:
    """``@buldoz-dev/buldoz <version>``: the package serving the worker, as
    the project's import map resolves ``@buldoz-dev/buldoz/provider-host``.
    A ``jsr:`` mapping gives its version (requirement); a local path the
    version in the package's own ``deno.json`` (never the path: the
    fingerprint is the same on another machine)."""
    imports = config.get("imports") if isinstance(config.get("imports"), Mapping) else {}
    target = imports.get(DENO_HOST_MODULE) or imports.get(f"{DENO_SDK}/") or imports.get(DENO_SDK)
    if not isinstance(target, str) or not target:
        raise _config_error(f"[providers] {kind}: {config_file.name} does not map {DENO_SDK} (or "
                            f"{DENO_HOST_MODULE}) in its imports: the Deno worker runs {DENO_HOST_MODULE} "
                            "(19 § The worker)")
    if target.startswith(f"jsr:{DENO_SDK}@"):
        version = target[len(f"jsr:{DENO_SDK}@"):].split("/", 1)[0]
        return f"{DENO_SDK} {version}"
    if target.startswith(("jsr:", "npm:", "http:", "https:")):
        return f"{DENO_SDK} {target}"
    path = Path(target[len("file://"):] if target.startswith("file://") else target)
    if not path.is_absolute():
        path = config_file.parent / path
    for directory in [path, *path.parents]:
        manifest = directory / "deno.json"
        if manifest.is_file():
            try:
                package = json.loads(manifest.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if package.get("name") == DENO_SDK:
                return f"{DENO_SDK} {package.get('version') or '0.0.0'}"
    raise _config_error(f"[providers] {kind}: {config_file.name} maps {DENO_SDK} to {target}, which is not a "
                        f"checkout of {DENO_SDK} (no deno.json naming it)")


def lock_entry(kind: str, spec: Mapping[str, Any], root: Path) -> dict[str, Any]:
    """The ``providers.<kind>`` project shape (19 § Fingerprint and lock),
    fingerprint included, computed from the checkout — never from a process."""
    from buldoz_core.hashing import digest

    project_rel = str(spec["project"])
    code_dirs = [str(c) for c in spec.get("code") or []]
    found = _builtin(project_rel)
    boundary = [] if found is not None else [project_rel]
    missing = [p for p in [*boundary, *code_dirs] if not (root / p).is_dir()]
    if missing:
        raise _config_error(f"[providers] {kind}: directory not found under the project root: "
                            f"{', '.join(missing)}")
    try:
        manifest = source_manifest(root, [root / p for p in [*boundary, *code_dirs]])
        if found is not None:  # the built-in's own code, pinned with the code dirs
            manifest = sorted([*builtin_manifest(project_rel, found.directory), *manifest])
    except OSError as exc:
        raise _config_error(f"[providers] {kind}: cannot fingerprint {project_rel}: {exc}") from None
    runtime = str(spec.get("runtime") or "python")
    if runtime == "deno":
        config_file, config = deno_config(kind, root)
        runtime_label = _deno_runtime_label(kind, deno_executable(kind))
        sdk_label = _deno_sdk_label(kind, config_file, config)
    else:
        runtime_label, sdk_label = _runtime_label(), _sdk_label()
    entry: dict[str, Any] = {
        "project": project_rel,
        "code_dirs": code_dirs,
        "runtime": runtime_label,
        "sdk": sdk_label,
        "code": digest(manifest),
        "deps": _lockfile_hash(root, runtime),
    }
    entry["fingerprint"] = digest([entry["project"], entry["code_dirs"], entry["code"], entry["deps"],
                                   entry["runtime"], entry["sdk"]])
    return entry


# --------------------------------------------------------------------------- declaration and bundle


def write_declaration(kind: str, spec: Mapping[str, Any], root: Path) -> Path:
    """The ``<declaration.json>`` the worker host takes (19 § The worker),
    under ``.buldoz/providers/`` (regenerated on every resolve)."""
    project = str(spec["project"])
    found = _builtin(project)
    allow = _allow(spec.get("allow") or {}, root)
    if found is not None:
        allow.update(found.allow)  # what the built-in implies (bdz.Command: run = true), shown here
    declaration: dict[str, Any] = {
        "kind": kind,
        "project": project if found is not None else str(root / project),
        "code": [str(root / str(c)) for c in spec.get("code") or []],
        "root": str(root),
        "allow": allow,  # enforced by the host's guard (19 § Allowances); Deno's flags (PP5)
        "action_tags": True,  # each Apply's lines tagged, for the apply output (19 § The worker)
    }
    if spec.get("runtime") == "deno":
        declaration["runtime"] = "deno"
    target = root / ".buldoz" / "providers" / f"{kind}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(declaration, indent=2, sort_keys=True) + "\n"
    if not target.is_file() or target.read_text("utf-8") != body:
        target.write_text(body, "utf-8")
    return target


def deno_flags(*, boundary: str, code: Iterable[str], declaration: str, allow: Mapping[str, Any], config: str,
               passed: Iterable[str], lock: str | None = None) -> list[str]:
    """The Deno worker's sandbox (19 § Allowances), after ``deno run``:

    - always: no prompt, cached dependencies only (never a download), the
      project's ``deno.lock`` checked and never written (``--lock=<root>/
      deno.lock --frozen``, decided 12-23: a cached remote module that does
      not match it, or one it does not pin, is refused — without a
      ``deno.lock`` only local modules load), the project's ``deno.json``
      (its import map resolves the host and the provider's imports), no FFI,
      no system information;
    - what the host itself needs, and nothing else: its socket
      (``net`` for ``unix:<worker>/plugin.sock``, ``read``/``write`` of that
      one path), the declaration file (``read``) and the go-plugin variables
      (``HOST_VARIABLES``, deleted and revoked by the host before any
      provider code runs);
    - net: only the socket unless ``allow.net`` (hosts added — Deno enforces
      them — or ``true``: ``--allow-net``); ``--deny-run`` unless
      ``allow.run = true``;
    - reads: the worker's temp dir, the boundary and the ``code`` dirs, plus
      ``allow.read`` (absolute paths); writes: the temp dir, plus
      ``allow.write``;
    - environment: ``TMPDIR`` (the temp dir), every variable the engine
      passes (``passed``: the ``pass_env`` matches and the ``env`` keys — a
      variable passed is a variable readable, one declaration), plus
      ``allow.env`` (names or ``PREFIX_*``: variables the engine passes
      anyway, its allowlist — ``HOME``, ``PATH``, ``LANG``…).

    The host module is Deno's main module (its own imports need no read
    permission); the provider's modules are imported dynamically, so a
    project file outside the read list is refused by Deno itself (19 §
    Import boundary). ``WORKER_DIR`` stands for the launch's directory."""
    net = allow.get("net")
    socket = f"{WORKER_DIR}/plugin.sock"
    tmp = f"{WORKER_DIR}/tmp"
    hosts = [str(h) for h in net] if isinstance(net, list) else []
    reads = [socket, tmp, declaration, boundary, *code, *(allow.get("read") or [])]
    writes = [socket, tmp, *(allow.get("write") or [])]
    envs = [*HOST_VARIABLES, "TMPDIR", *passed, *(allow.get("env") or [])]
    for value in [*reads, *writes, *envs, *hosts]:
        if "," in value:  # Deno's permission lists are comma-separated, with no escape
            raise ValueError(f"a comma cannot be given to Deno's permission flags: {value}")
    lock = lock or str(Path(config).parent / "deno.lock")
    flags = ["--quiet", "--no-prompt", "--cached-only", f"--lock={lock}", "--frozen", f"--config={config}",
             "--deny-ffi", "--deny-sys"]
    flags.append("--allow-net" if net is True else f"--allow-net={','.join([f'unix:{socket}', *hosts])}")
    flags.append("--allow-run" if allow.get("run") is True else "--deny-run")
    flags += [f"--allow-read={','.join(_unique(reads))}", f"--allow-write={','.join(_unique(writes))}",
              f"--allow-env={','.join(_unique(envs))}"]
    return flags


def _unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


def deno_command(kind: str, spec: Mapping[str, Any], root: Path, env: Mapping[str, str],
                 declaration: Path) -> tuple[list[str], dict[str, str]]:
    """The command and environment of a Deno worker (19 § The worker):
    ``deno run <deno_flags> @buldoz-dev/buldoz/provider-host <declaration>
    <worker dir>`` — the provider process itself, which the engine launches
    and talks to like any provider. ``env`` is the provider's (``pass_env``
    matches, ``env`` values); the worker also gets Deno's cache
    (``DENO_DIR``), ``NO_COLOR``, ``DENO_NO_UPDATE_CHECK`` and ``TMPDIR``."""
    from .synth import _deno_dir

    config_file, _ = deno_config(kind, root)
    allow = _allow(spec.get("allow") or {}, root)
    try:
        flags = deno_flags(boundary=str(root / str(spec["project"])),
                           code=[str(root / str(c)) for c in spec.get("code") or []],
                           declaration=str(declaration), allow=allow, config=str(config_file), passed=sorted(env))
    except ValueError as exc:
        raise _config_error(f"[providers] {kind}: {exc}") from None
    command = [deno_executable(kind), "run", *flags, DENO_HOST_MODULE, str(declaration), WORKER_DIR]
    worker_env = {**env, "DENO_DIR": _deno_dir(), "NO_COLOR": "1", "DENO_NO_UPDATE_CHECK": "1",
                  "TMPDIR": f"{WORKER_DIR}/tmp"}
    return command, worker_env


def worker_launch(command: list[str], env: Mapping[str, str] | None,
                  socket_dir: str) -> tuple[list[str], dict[str, str] | None]:
    """The command and environment of one launch: ``WORKER_DIR`` replaced by
    a fresh directory under ``socket_dir`` (mode 0700, removed with it) with
    its ``tmp`` subdirectory — the worker's socket and temp dir. A command
    without ``WORKER_DIR`` (a Python worker) is returned as is."""
    if not any(WORKER_DIR in part for part in command):
        return list(command), dict(env) if env is not None else None
    worker = tempfile.mkdtemp(prefix="w-", dir=socket_dir)
    os.mkdir(os.path.join(worker, "tmp"), 0o700)
    expanded = [part.replace(WORKER_DIR, worker) for part in command]
    return expanded, ({k: v.replace(WORKER_DIR, worker) for k, v in env.items()} if env is not None else None)


def _allow(allow: Mapping[str, Any], root: Path) -> dict[str, Any]:
    """The declaration's ``allow``: as declared, ``read``/``write`` paths made
    absolute (relative ones are under the project root)."""
    out = dict(allow)
    for key in ("read", "write"):
        if key in out:
            out[key] = [str(root / str(p)) for p in out[key]]
    return out


def cache_root() -> Path:
    """``~/.cache/buldoz/registry/`` (11 § Pinning and distribution): bundles
    keyed by their root hash."""
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "buldoz" / "registry"


def cached_bundle(kind: str, entry: Mapping[str, Any], lock: Any) -> str | None:
    """The cached bundle of the provider pinned as ``entry`` when the lock
    pins exactly it and the cache holds it; None otherwise. Starts nothing."""
    registry = lock.registry_pin(kind)
    if lock.provider_pin(kind) != dict(entry) or registry is None or registry.get("version") != entry["fingerprint"]:
        return None
    target = cache_root() / registry["root"]
    return str(target) if (target / "manifest.json").is_file() else None


def ensure_bundle(kind: str, entry: Mapping[str, Any], lock: Any, *, locked: bool,
                  command: list[str], env: Mapping[str, str]) -> tuple[str, str]:
    """``(bundle directory, root hash)`` for the provider pinned as ``entry``.

    Resolve mode generates the bundle on a cache miss (the worker starts
    once) and pins the lock; strict mode refuses any mismatch before a
    worker could start."""
    fingerprint = entry["fingerprint"]
    pinned = lock.provider_pin(kind)
    registry = lock.registry_pin(kind)
    if locked:
        if pinned is None or "fingerprint" not in pinned:
            raise _config_error(f"[providers] {kind}: project provider is not pinned in buldoz.lock "
                                "(run without --locked to resolve it)")
        if pinned != dict(entry):
            changed = sorted(k for k in entry if pinned.get(k) != entry[k])
            raise _config_error(
                f"[providers] {kind}: the project provider changed since buldoz.lock pinned it "
                f"(computed fingerprint {fingerprint}, pinned {pinned.get('fingerprint')}; changed: "
                f"{', '.join(changed)}); no worker was started (run without --locked to re-resolve)")
        if registry is None or registry.get("version") != fingerprint:
            raise _config_error(f"[providers] {kind}: registries.{kind} is not pinned in buldoz.lock "
                                "(run without --locked to resolve it)")
        target = cache_root() / registry["root"]
        if not (target / "manifest.json").is_file():
            # A lost cache: rebuild by starting the worker whose fingerprint
            # matches the lock — that code is the reviewed code (19).
            root = _generate(kind, command, env, fingerprint)
            if root != registry["root"]:
                raise _config_error(f"[providers] {kind}: rebuilt bundle root {root} differs from the "
                                    f"pinned {registry['root']} (run without --locked to re-resolve)")
        return str(target), registry["root"]

    if pinned == dict(entry) and registry is not None and registry.get("version") == fingerprint:
        target = cache_root() / registry["root"]
        if (target / "manifest.json").is_file():
            return str(target), registry["root"]  # cache hit: no worker starts
    root = _generate(kind, command, env, fingerprint)
    lock.pin_provider(kind, entry)
    lock.pin_registry(kind, fingerprint, root)
    return str(cache_root() / root), root


def _generate(kind: str, command: list[str], env: Mapping[str, str], fingerprint: str) -> str:
    """Start the worker once, read its compiled entries from ``Describe``
    (``TypeInfo.entry``), validate them, write and cache the bundle
    (19 § Types and the registry); returns the root hash."""
    from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
    from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
    from buldoz_provider.goplugin import PluginError, launch

    from . import perf
    from .environment import provider_env

    entries: list[dict[str, Any]] = []
    socket_dir = tempfile.mkdtemp(prefix="trb-", dir="/tmp")
    os.chmod(socket_dir, 0o700)
    try:
        with perf.phase("project_provider.describe"):
            try:
                argv, child_env = worker_launch(command, provider_env(env), socket_dir)
                client = launch(argv, env=child_env, versions=(6,), socket_dir=socket_dir,
                                timeout=30.0, on_stderr=worker_output(kind))
            except PluginError as exc:
                raise _config_error(f"[providers] {kind}: the worker failed to start: {exc}"
                                    f"{deno_lock_hint(str(exc))}") from None
            try:
                stub = pb_grpc.ExtensionStub(client.channel)
                response = stub.Describe(pb.DescribeRequest(), timeout=30.0)
            except Exception as exc:  # grpc.RpcError: no buldoz.v1, crash…
                raise _config_error(f"[providers] {kind}: Describe failed: {exc}") from None
            finally:
                client.shutdown(wait=False)
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)
    for name in sorted(response.types):
        info = response.types[name]
        if not info.entry.json:
            raise _config_error(f"[providers] {kind}: the worker declared no compiled entry for {name} "
                                "(TypeInfo.entry, 05 § describe)")
        compiled = json.loads(info.entry.json)
        if not name.startswith(f"{kind}:") or compiled.get("type") != name:
            raise _config_error(f"[providers] {kind}: the worker declared {name!r} outside its namespace "
                                f"(the [providers] key names the kind and the namespace, 19)")
        entries.append(compiled)
    if not entries:
        raise _config_error(f"[providers] {kind}: the worker declared no types")
    return _write_cached(kind, entries, fingerprint)


def deno_lock_hint(message: str) -> str:
    """19 § Import boundary (PP5-4, decided 12-23): what a Deno worker's
    refusal by its ``--frozen`` lock check means, appended to the error."""
    if "lockfile is out of date" in message:
        return ("\n(19 § Import boundary: a Deno project provider loads a remote module — jsr:, npm:, https: — "
                "only as the project's deno.lock pins it, and only local modules without a deno.lock. Pin it "
                "with `deno install --entrypoint <the provider's mod.ts>` and commit deno.lock: the lock diff is "
                "the review)")
    if "Integrity check failed" in message:
        return ("\n(19 § Import boundary: the cached copy of a remote module does not match the project's "
                "deno.lock: refused. `deno install --reload --entrypoint <the provider's mod.ts>` fetches it again; a "
                "deno.lock edited by hand is checked the same way)")
    return ""


class ActionLines:
    """19 § The worker, PP4 open question 2 (decided 12-23): the engine's
    capture of a project worker's lines per action, with no protocol change.

    The engine asks the host for action tags (the declaration's
    ``action_tags``): while it serves an ``Apply``, every line it writes
    starts with ``[bdz:<tag>] `` (``<tag>``: the first 16 characters of the
    request's ``client_token``) and the bare ``[bdz:<tag>]`` line ends it,
    before the answer. ``open`` before the call, ``close`` after: the lines of
    that call, once its end line arrived (the stderr pipe and the gRPC answer
    race; bounded by ``END_WAIT``). A host that never writes the end line (an
    older one) is waited for once; its untagged lines go to the one action in
    flight, when there is exactly one."""

    END_WAIT = 2.0
    TAG_LEN = 16
    _TAGGED = re.compile(r"^\[bdz:([0-9A-Za-z_-]{1,64})\](?: (.*))?$", re.S)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lines: dict[str, list[str]] = {}
        self._ended: dict[str, threading.Event] = {}
        self.tags = True  # the host writes end lines (False after one never came)

    def open(self, client_token: str) -> str | None:
        tag = (client_token or "")[:self.TAG_LEN]
        if not tag:
            return None
        with self._lock:
            self._lines[tag] = []
            self._ended[tag] = threading.Event()
        return tag

    def close(self, tag: str | None, *, answered: bool) -> list[str]:
        """The lines of the call tagged ``tag`` (none when it was not tagged)."""
        if tag is None:
            return []
        ended = self._ended.get(tag)
        if answered and self.tags and ended is not None and not ended.wait(self.END_WAIT):
            self.tags = False  # the host does not tag: never wait again
        with self._lock:
            self._ended.pop(tag, None)
            return self._lines.pop(tag, [])

    def feed(self, line: str) -> str | None:
        """One worker line: routed to its action; the text to log (the tag
        removed), or None for an end line."""
        found = self._TAGGED.match(line)
        with self._lock:
            if found is None:
                if len(self._lines) == 1:
                    next(iter(self._lines.values())).append(line)
                return line
            tag, text = found.group(1), found.group(2)
            if text is None:
                ended = self._ended.get(tag)
                if ended is not None:
                    ended.set()
                return None
            if tag in self._lines:
                self._lines[tag].append(text)
            return text


def worker_output(kind: str, lines: ActionLines | None = None) -> Any:
    """19 § The worker: a project worker's stdout/stderr are captured as the
    engine's log lines (``-v`` shows them, redacted by the run's redactor,
    15 § Redaction; the host already redacts the sensitive values it saw),
    and each ``Apply``'s lines kept for its action (``ActionLines``)."""
    import logging

    log = logging.getLogger("buldoz.engine.project")

    def emit(line: str) -> None:
        text: str | None = line.rstrip("\n")
        if lines is not None:
            text = lines.feed(text)
        if text is not None and text.strip():
            log.info("project provider %s: %s", kind, text)

    return emit


def _check_build_rules(kind: str, entries: list[dict[str, Any]]) -> None:
    """The build rules of 11 (registry-entry.schema.json's top-level
    description). ``buldoz-registry`` depends on the engine, so the import is
    lazy; without the build tool installed the schema validation of
    ``write_bundle`` still runs."""
    try:
        from buldoz_registry.checks import check_entries
    except ImportError:
        return
    diags = check_entries({e["type"]: e for e in entries}, ns=kind, vectors={}, check_vectors=True)
    if diags:
        first = "; ".join(f"{d.code}: {d.message}" for d in diags[:5])
        raise _config_error(f"[providers] {kind}: the declared entries violate the build rules: {first}")


def _write_cached(kind: str, entries: list[dict[str, Any]], fingerprint: str) -> str:
    from buldoz_core.registry import RegistryError, write_bundle

    _check_build_rules(kind, entries)
    base = cache_root()
    base.mkdir(parents=True, exist_ok=True)
    build = Path(tempfile.mkdtemp(prefix=".build-", dir=base))
    try:
        try:
            root = write_bundle(build, ns=kind, version=fingerprint, entries=entries)
        except RegistryError as exc:
            raise _config_error(f"[providers] {kind}: invalid registry entry: {exc}") from None
        target = base / root
        if not (target / "manifest.json").is_file():
            try:
                os.rename(build, target)  # same filesystem: atomic publish
                return root
            except OSError:
                if not (target / "manifest.json").is_file():
                    raise
        return root
    finally:
        shutil.rmtree(build, ignore_errors=True)


# --------------------------------------------------------------------------- state upgrades (PP2)


class StateNewerThanCode(Exception):
    """19 § State: a row's ``provider_schema`` is newer than the type's
    declared ``schema_version`` — provider code older than its state."""


_LIVE = ("live", "partial", "tainted")


def upgrade_rows(rows: Mapping[str, Mapping[str, Any]], bundles: Mapping[str, Any], clients: Mapping[str, Any],
                 backends: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """19 § State: ``{address: upgraded row data}`` for the live rows of
    project types whose ``provider_schema`` is older than the entry's
    ``schema_version`` (absent: 1). The worker's ``UpgradeResourceState`` is
    called once per row with the recorded version and the row's state — its
    applied inputs (as sent, secrets as HMACs) over its last observed values;
    the answer becomes ``applied_inputs`` (its non-output values),
    ``observed`` (all of it) and, when its identifier outputs changed, the
    identifier and pid (05's engine-built format). ``private`` passes
    unchanged. Raises ``StateNewerThanCode`` for a row newer than the code;
    a refused upgrade raises the worker's ``ProviderError``."""
    from buldoz_core import digest
    from buldoz_core.jcs import canonical_str

    out: dict[str, dict[str, Any]] = {}
    for address, data in sorted(rows.items()):
        if data.get("status") not in _LIVE or not data.get("type"):
            continue
        backend = data.get("backend")
        backend_id = backend if isinstance(backend, str) else (backend or {}).get("id")
        kind = (backends.get(backend_id) or {}).get("kind")
        client = clients.get(kind) if kind else None
        if not getattr(client, "project", False):
            continue
        type_name = data["type"]
        bundle = bundles.get(type_name.split(":", 1)[0])
        if bundle is None:
            continue
        entry = bundle.entry(type_name)
        declared = int(entry.get("schema_version") or 1)
        recorded = int(data.get("provider_schema") or 1)
        if recorded > declared:
            raise StateNewerThanCode(
                f"{address} ({type_name}) was written with schema_version {recorded}; the provider code declares "
                f"{declared}: provider code older than its state (19 § State) — restore the newer code")
        if recorded == declared:
            continue
        state = {**(data.get("observed") or {}), **(data.get("applied_inputs") or {})}
        upgraded = client.upgrade_state(type_name, recorded, state)
        read_only = {str(p[0]) for p in entry.get("read_only") or []}
        applied = {k: v for k, v in upgraded.items() if k not in read_only}
        new = dict(data)
        new.update({"observed": dict(upgraded), "provider_schema": declared})
        if not data.get("applied_unknown"):  # after a rebuild nothing was applied: it stays unknown
            new.update({"applied_inputs": applied, "applied_hash": digest(applied)})
        primary = [str(p[0]) for p in (entry.get("identity") or {}).get("primary") or []]
        identifier = {k: upgraded[k] for k in primary if k in upgraded}
        if primary and len(identifier) == len(primary) and identifier != data.get("identifier"):
            new["identifier"] = identifier
            new["pid"] = f"{kind}/{type_name}/{canonical_str(identifier)}"
        out[address] = new
    return out
