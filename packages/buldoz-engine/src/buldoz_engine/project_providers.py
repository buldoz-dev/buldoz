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
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

__all__ = ["StateNewerThanCode", "cache_root", "cached_bundle", "ensure_bundle", "lock_entry", "source_manifest",
           "upgrade_rows", "worker_output", "write_declaration"]

# 19 § Fingerprint and lock: what the canonical source manifest excludes.
_EXCLUDED_DIRS = ("__pycache__", "node_modules")
# 19 § Import boundary: the engine hashes the project lockfile, not the
# installed environment (the stated limitation).
_LOCKFILES = ("uv.lock", "deno.lock", "package-lock.json")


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


def _lockfile_hash(root: Path) -> str | None:
    """Hash of the project lockfile bytes; None when the project has none."""
    for name in _LOCKFILES:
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
    entry: dict[str, Any] = {
        "project": project_rel,
        "code_dirs": code_dirs,
        "runtime": _runtime_label(),
        "sdk": _sdk_label(),
        "code": digest(manifest),
        "deps": _lockfile_hash(root),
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
    declaration = {
        "kind": kind,
        "project": project if found is not None else str(root / project),
        "code": [str(root / str(c)) for c in spec.get("code") or []],
        "root": str(root),
        "allow": allow,  # enforced by the host's guard (19 § Allowances)
    }
    target = root / ".buldoz" / "providers" / f"{kind}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(declaration, indent=2, sort_keys=True) + "\n"
    if not target.is_file() or target.read_text("utf-8") != body:
        target.write_text(body, "utf-8")
    return target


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
                client = launch(command, env=provider_env(env), versions=(6,), socket_dir=socket_dir,
                                timeout=30.0, on_stderr=worker_output(kind))
            except PluginError as exc:
                raise _config_error(f"[providers] {kind}: the worker failed to start: {exc}") from None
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


def worker_output(kind: str) -> Any:
    """19 § The worker: a project worker's stdout/stderr are captured as the
    engine's log lines (``-v`` shows them, redacted by the run's redactor,
    15 § Redaction; the host already redacts the sensitive values it saw)."""
    import logging

    log = logging.getLogger("buldoz.engine.project")

    def emit(line: str) -> None:
        text = line.rstrip("\n")
        if text.strip():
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
