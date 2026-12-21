"""The lock file, ``buldoz.lock`` (docs/specs/m0/06-synth-rpc.md § Lock file).

It pins every external, non-deterministic input of synth: lookups, inventory
reads and user data sources (plus provider binaries and registry bundles,
which this module carries through untouched).

- Entry key: ``sha256(JCS([kind, backend|null, args, source_hash|null]))``.
- ``lock_hash`` of a synth: ``sha256(JCS({key: value}))`` over the entries
  that synth consumed, values only (``resolved_at`` excluded).
- File format on disk: **deterministic pretty JSON** (keys sorted, 2-space
  indent, UTF-8, trailing newline). It is committed and reviewed, so a
  one-line JCS file would make every diff unreadable; nothing hashes the
  file bytes, only entry contents, so the layout is free to be readable.
- Values never hold a secret: a result the resolver marks sensitive is
  accepted only as a secret-ref object (15-secrets.md).
"""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from buldoz_core.hashing import digest
from buldoz_core.schema import Validator

__all__ = ["LockError", "LockFile", "LockMiss", "SensitiveValue", "lock_key", "lock_schema"]

LOCK_VERSION = 1


class LockError(ValueError):
    """The lock file is malformed or an entry violates its schema."""


class LockMiss(LookupError):
    """Strict mode: the call is not in the lock file. ``origin`` is the
    program location the front-end sent with the call, if any."""

    def __init__(self, kind: str, key: str, origin: Any = None):
        where = f" at {origin.get('file')}:{origin.get('line')}" if isinstance(origin, dict) else ""
        super().__init__(f"{kind} is not in buldoz.lock{where} (run without --locked to resolve it)")
        self.kind, self.key, self.origin = kind, key, origin


class SensitiveValue(ValueError):
    """A sensitive result that is not a secret ref cannot go into the lock."""


@cache
def lock_schema() -> dict[str, Any]:
    """Packaged copy of docs/specs/m0/lock.schema.json (kept identical by a test)."""
    text = resources.files("buldoz_engine").joinpath("schemas/lock.schema.json").read_text("utf-8")
    return json.loads(text)


@cache
def _validator() -> Validator:
    return Validator(lock_schema())


@cache
def _entry_validator() -> Validator:
    defs = lock_schema()["$defs"]
    return Validator({"$ref": "#/$defs/entry", "$defs": defs})


@cache
def _provider_validator() -> Validator:
    defs = lock_schema()["$defs"]
    return Validator({"$ref": "#/$defs/provider", "$defs": defs})


def lock_key(kind: str, backend: Mapping[str, Any] | None, args: Any, source_hash: str | None) -> str:
    return digest([kind, dict(backend) if backend is not None else None, args, source_hash])


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_secret_ref(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == {"$t", "ref"} and value["$t"] == "secret"


class LockFile:
    """In-memory lock file; ``save()`` writes it back only if it changed."""

    def __init__(self, data: dict[str, Any] | None = None, path: Path | None = None):
        self.data: dict[str, Any] = data or {"lock_version": LOCK_VERSION, "entries": {}}
        self.path = path
        self.changed = False
        errors = sorted(_validator().iter_errors(self.data), key=lambda e: list(e.absolute_path))
        if errors:
            raise LockError("; ".join(f"{list(e.absolute_path)}: {e.message}" for e in errors[:5]))
        for key, entry in self.data["entries"].items():
            source = (entry.get("source") or {}).get("hash")
            expected = lock_key(entry["kind"], entry.get("backend"), entry["args"], source)
            if key != expected:
                raise LockError(f"entry {key} does not match its content (expected key {expected})")

    @classmethod
    def load(cls, path: str | Path) -> LockFile:
        """Load ``path``; a missing file is an empty lock (saved on first write)."""
        path = Path(path)
        if not path.exists():
            return cls(path=path)
        try:
            data = json.loads(path.read_text("utf-8"))
        except ValueError as exc:
            raise LockError(f"{path}: {exc}") from None
        return cls(data, path)

    # ------------------------------------------------------------------ entries

    @property
    def entries(self) -> dict[str, dict[str, Any]]:
        return self.data["entries"]

    def get(self, key: str) -> dict[str, Any] | None:
        return self.entries.get(key)

    def put(
        self,
        kind: str,
        backend: Mapping[str, Any] | None,
        args: Any,
        value: Any,
        *,
        source: Mapping[str, str] | None = None,
        sensitive: bool = False,
    ) -> str:
        """Record a resolved call; returns its key. Refuses sensitive plaintext."""
        if sensitive and not is_secret_ref(value):
            raise SensitiveValue(f"{kind}: a sensitive result can only be locked as a secret ref")
        key = lock_key(kind, backend, args, source["hash"] if source else None)
        entry: dict[str, Any] = {"kind": kind, "args": copy.deepcopy(args), "value": copy.deepcopy(value),
                                 "resolved_at": _now()}
        if backend is not None:
            entry["backend"] = dict(backend)
        if source is not None:
            entry["source"] = dict(source)
        errors = list(_entry_validator().iter_errors(entry))
        if errors:
            raise LockError(f"{kind}: {errors[0].message}")
        previous = self.entries.get(key)
        if previous is None or previous["value"] != entry["value"]:
            self.entries[key] = entry
            self.changed = True
        return key

    # ------------------------------------------------------------------ registries (11 § Pinning)

    def registry_pin(self, ns: str) -> dict[str, Any] | None:
        """``{version, root}`` pinned for namespace ``ns``, if any."""
        pin = (self.data.get("registries") or {}).get(ns)
        return dict(pin) if pin else None

    def pin_registry(self, ns: str, version: str, root: str) -> None:
        """Record (resolve mode) the bundle a namespace resolved to."""
        pins = self.data.setdefault("registries", {})
        if pins.get(ns) != {"version": version, "root": root}:
            pins[ns] = {"version": version, "root": root}
            self.changed = True

    # ------------------------------------------------------------------ providers (13 § Providers)

    def provider_pin(self, kind: str) -> dict[str, Any] | None:
        """``{source, version, hashes, protocols?, executables?}`` pinned for backend kind ``kind``."""
        pin = (self.data.get("providers") or {}).get(kind)
        return copy.deepcopy(pin) if pin else None

    def pin_provider(self, kind: str, pin: Mapping[str, Any]) -> None:
        """Record (resolve mode) the provider a kind installed: only the
        schema's keys are kept. A project provider's pin takes the project
        shape (19 § Fingerprint and lock), ``deps: null`` and ``code_dirs: []``
        included."""
        if "project" in pin:
            entry = {k: copy.deepcopy(pin[k])
                     for k in ("project", "code_dirs", "runtime", "sdk", "code", "deps", "fingerprint")}
        else:
            entry = {k: copy.deepcopy(pin[k]) for k in ("source", "version", "protocols", "hashes", "executables")
                     if pin.get(k)}
        errors = list(_provider_validator().iter_errors(entry))
        if errors:
            raise LockError(f"providers.{kind}: {errors[0].message}")
        pins = self.data.setdefault("providers", {})
        if pins.get(kind) != entry:
            pins[kind] = entry
            self.changed = True

    def lock_hash(self, consumed: Iterable[str]) -> str:
        """``sha256(JCS({key: value}))`` over the consumed keys (01 § lock_hash)."""
        return digest({key: self.entries[key]["value"] for key in consumed})

    def unused(self, consumed: Iterable[str]) -> list[str]:
        """Keys no synth consumed (what ``bdz lock prune`` reports)."""
        used = set(consumed)
        return sorted(k for k in self.entries if k not in used)

    # ------------------------------------------------------------------ disk

    def dumps(self) -> str:
        return json.dumps(self.data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    def save(self, path: str | Path | None = None) -> bool:
        """Write the file if it changed (or to a new path); returns True if written."""
        target = Path(path) if path is not None else self.path
        if target is None:
            raise LockError("no path to save the lock file to")
        if not self.changed and path is None and target.exists():
            return False
        _replace_atomically(target, self.dumps().encode("utf-8"))
        self.path, self.changed = target, False
        return True


def _replace_atomically(target: Path, body: bytes) -> None:
    """Write ``body`` to a temporary file beside ``target``, flush it to disk,
    then rename it over ``target``: a crash leaves the old file or the new
    one, never a truncated one. An existing file keeps its mode."""
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        mode = target.stat().st_mode & 0o7777
    except FileNotFoundError:
        mode = None
    try:
        with open(tmp, "wb") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:  # the rename itself, durable
        fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass
