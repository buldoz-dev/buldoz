"""Plan files (docs/plan/step10-planfile.md; 08 § Artifact, 15).

A plan file is the artifact's JCS bytes, named ``<stack>.<hash12>.bdz-plan``
where ``hash12`` is the first 12 hex digits of ``plan_hash`` (the hash of
the whole document). Applying one needs nothing but the file, the store,
the providers and the secrets: the registry entries come from the artifact
(``EmbeddedRegistry``), the backend instances and node facts from its
``backends`` and ``nodes``.

Errors (``PlanFileError.code``):

==============================  ==============================================
planfile.unreadable             not a file, or not JSON
planfile.not_canonical          the bytes are not the JCS form (modified by hand
                                or by a tool): the hash would not identify them
planfile.invalid                fails plan.schema.json
planfile.hash_mismatch          the name's hash12 or ``--expect-hash`` differs
                                from the hash of the content
planfile.registry               an embedded entry differs from its entry hash,
                                fails the entry schema, or names another type
                                (or function: 20 § Unknowns, FN4)
planfile.unauthenticated       (apply) the plan has no valid ``.auth`` sidecar
                                for this store's HMAC key and no
                                ``--expect-hash`` vouches for it
planfile.auth_invalid           (apply) the sidecar's MAC, made with this
                                store's key, does not match: the plan or the
                                sidecar was modified (refused even with
                                ``--expect-hash``)
planfile.sensitive_literal      (write) the plan sends sensitive literal values
                                it does not carry sealed (``sealed``, step 14:
                                needs the store keys), or literals a
                                --no-secrets plan could not hash
==============================  ==============================================

Authentication (08 § Apply step 1 ◆): next to the plan, ``write_plan``
writes ``<plan file>.auth``, ``{"plan_hash", "key_id", "mac"}`` with ``mac``
the HMAC-SHA256, under the run's HMAC key (the store's, 15), of
``buldoz/plan-auth/v1 \0 store_id \0 plan_hash``. Anyone who can rewrite
the plan can recompute its hash and its name, not this MAC. No sidecar is
written when the run has no HMAC key (``--no-secrets``) or only the public
legacy key of an older keyless store.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from buldoz_core import CanonicalizationError, canonicalize, digest
from buldoz_core.registry import RegistryError
from buldoz_core.schema import Validator, validator

from .function_entries import function_rules, function_validator, is_function_ref

__all__ = ["EmbeddedRegistry", "PlanFileError", "check_plan_auth", "load_plan", "plan_file_name", "write_plan"]

_AUTH_DOMAIN = b"buldoz/plan-auth/v1"
_PUBLIC_KEYS = (b"", b"buldoz-plan-hmac")  # no key; crypto.LEGACY_HMAC, public

_NAME = re.compile(r"^(?P<stack>.+)\.(?P<hash12>[0-9a-f]{12})\.bdz-plan$")


class PlanFileError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.where = ""


def _plan_validator() -> Validator:
    """plan.schema.json with its $refs to the IR and registry-entry schemas (compiled, shared)."""
    return validator("plan")


def plan_file_name(artifact: Mapping[str, Any]) -> str:
    return f"{artifact['stack']}.{digest(artifact).split(':', 1)[1][:12]}.bdz-plan"


def _sensitive_literals(value: Any, path: tuple = ()) -> list[tuple]:
    """HMACs without a ``ref``: values the executor can only send if it holds
    their plaintext (sensitive literals of the program)."""
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in _sensitive_literals(v, path + (i,))]
    if not isinstance(value, Mapping):
        return []
    if value.get("$t") == "hmac":
        return [] if value.get("ref") or value.get("from") else [path]
    if value.get("$t") == "unknown" and value.get("literal"):
        return [path]
    return [p for k, v in value.items() for p in _sensitive_literals(v, path + (k,))]


def write_plan(artifact: Mapping[str, Any], directory: str | Path, *,
               mac_key: tuple[str, bytes] | None = None) -> Path:
    """Write the artifact as ``<stack>.<hash12>.bdz-plan`` in ``directory``,
    and its ``.auth`` sidecar when ``mac_key`` (the run's HMAC key) is a real
    key."""
    sealed = artifact.get("sealed") or {}
    found = []
    for action in artifact.get("actions", []):
        for path in _sensitive_literals(action.get("after")):
            value: Any = action["after"]
            for step in path:
                value = value[step]
            if value.get("$t") != "hmac" or value.get("v") not in sealed:
                found.append((action["address"], path))
    if found:
        where = ", ".join(f"{address} {'/'.join(map(str, path))}" for address, path in found[:5])
        error = PlanFileError("planfile.sensitive_literal",
                              f"the plan sends sensitive values ({where}) it cannot carry — literals the program "
                              "marks sensitive, or values computed from secrets: configure the store keys "
                              "(settings encryption.kek, `bdz state keys init`) so they travel sealed, plan with "
                              "the secrets phase (a plan made without secrets cannot carry them), or use secret()")
        error.where = where  # the CLI words it for its user (◆ DX audit E2)
        raise error
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / plan_file_name(artifact)
    auth = _auth_path(path)
    if mac_key is not None and mac_key[1] not in _PUBLIC_KEYS:
        plan_hash = digest(artifact)
        record = {"plan_hash": plan_hash, "key_id": mac_key[0],
                  "mac": _plan_mac(mac_key[1], artifact["store_id"], plan_hash)}
        tmp = auth.with_name(auth.name + ".tmp")
        _write_private(tmp, canonicalize(record))
        tmp.replace(auth)
    else:
        auth.unlink(missing_ok=True)
    tmp = path.with_suffix(".tmp")
    _write_private(tmp, canonicalize(artifact))
    tmp.replace(path)
    return path


def _auth_path(path: Path) -> Path:
    return path.with_name(path.name + ".auth")


def _plan_mac(key: bytes, store_id: str, plan_hash: str) -> str:
    message = b"\0".join((_AUTH_DOMAIN, store_id.encode(), plan_hash.encode()))
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def check_plan_auth(path: str | Path, plan_hash: str, store_id: str, key: tuple[str, bytes] | None, *,
                    expect_hash: str | None = None) -> None:
    """08 § Apply step 1 ◆: the plan at ``path`` must carry a valid ``.auth``
    sidecar made with ``key`` (the store's HMAC key), unless ``expect_hash``
    (already checked against the content by ``load_plan``) vouches for it.
    A sidecar made with this very key that does not match is refused
    either way: something rewrote the plan or forged the sidecar."""
    auth = _auth_path(Path(path))
    usable = key is not None and key[1] not in _PUBLIC_KEYS
    reason = None
    try:
        record = json.loads(auth.read_bytes())
    except FileNotFoundError:
        record, reason = None, f"no {auth.name} next to it"
    except (OSError, ValueError) as exc:
        record, reason = None, f"{auth.name} is unreadable ({exc})"
    if record is not None and not usable:
        reason = "this store has no HMAC key to check it with (keyless store not yet applied once, --no-secrets)"
    elif isinstance(record, dict):
        if record.get("key_id") != key[0]:
            reason = f"{auth.name} was made with HMAC key {record.get('key_id')!r}, the store's is {key[0]!r}"
        elif not (isinstance(record.get("mac"), str) and hmac.compare_digest(
                record["mac"], _plan_mac(key[1], store_id, plan_hash))):
            raise PlanFileError("planfile.auth_invalid",
                                f"{auth.name} does not authenticate {Path(path).name} (plan {plan_hash}): "
                                "the plan or its .auth file was modified")
        else:
            return
    elif record is not None:
        reason = f"{auth.name} is not a JSON object"
    if expect_hash is None:
        raise PlanFileError("planfile.unauthenticated",
                            f"{Path(path).name} is not authenticated: {reason}. Apply a plan written by `bdz plan` "
                            "with its .auth file, or pass --expect-hash with the hash you reviewed")


def _write_private(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` owner-only (``0600``), whatever the umask:
    plan files carry sealed literals and HMACs of secrets (15)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)  # a leftover file keeps its old mode through O_CREAT
        os.write(fd, data)
    finally:
        os.close(fd)


def load_plan(path: str | Path, *, expect_hash: str | None = None) -> tuple[dict[str, Any], str]:
    """Read and verify a plan file: canonical bytes, schema, the name's
    ``hash12`` and ``expect_hash`` (08 § Apply step 1). Returns
    ``(artifact, plan_hash)``."""
    path = Path(path)
    try:
        raw = path.read_bytes()
        artifact = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise PlanFileError("planfile.unreadable", f"{path}: {exc}") from None
    try:
        canonical = canonicalize(artifact)
    except CanonicalizationError as exc:
        raise PlanFileError("planfile.not_canonical", f"{path}: {exc}") from None
    if canonical != raw.rstrip(b"\n"):
        raise PlanFileError("planfile.not_canonical", f"{path} is not stored as its JCS bytes (modified?)")
    plan_hash = digest(artifact)
    match = _NAME.match(path.name)
    if match and not plan_hash.split(":", 1)[1].startswith(match["hash12"]):
        raise PlanFileError("planfile.hash_mismatch", f"{path.name}: content hash is {plan_hash} (modified?)")
    if expect_hash is not None and expect_hash != plan_hash:
        raise PlanFileError("planfile.hash_mismatch", f"plan hash is {plan_hash}, expected {expect_hash}")
    if not isinstance(artifact, dict):
        raise PlanFileError("planfile.invalid", "not a JSON object")
    errors = sorted(_plan_validator().iter_errors(artifact), key=lambda e: list(e.absolute_path))
    if errors:
        e = errors[0]
        raise PlanFileError("planfile.invalid", f"{list(e.absolute_path)}: {e.message[:300]}"
                            + (f" (and {len(errors) - 1} more)" if len(errors) > 1 else ""))
    return artifact, plan_hash


class EmbeddedRegistry:
    """One namespace's registry entries as embedded in a plan (08 § Artifact
    ``registry``): the ``Bundle`` interface the engine uses (``entry``, ``in``,
    ``index``, ``types``), each entry checked against its entry hash on load.
    Function entries (20 § Unknowns, FN4: the signatures of the calls a plan
    leaves for apply) are keyed by their function ref, checked against
    function-entry.schema.json and its semantic rules, and served by
    ``embedded_function`` (``functions.Functions``); ``in`` and ``types``
    are about types only, ``index`` holds both, as a bundle's does."""

    def __init__(self, ns: str, root: str, embedded: Mapping[str, Mapping[str, Any]]):
        self.ns = ns
        self.root = root
        self.index: dict[str, str] = {}
        self._entries: dict[str, dict[str, Any]] = {}
        self._functions: dict[str, dict[str, Any]] = {}
        entry_validator = validator("registry-entry")
        for type_name, item in sorted(embedded.items()):
            entry = item["entry"]
            if digest(entry) != item["entry_hash"]:
                raise PlanFileError("planfile.registry",
                                    f"{type_name}: embedded entry does not match its hash {item['entry_hash']}")
            if is_function_ref(type_name):
                self._functions[type_name] = self._function(type_name, entry)
                self.index[type_name] = item["entry_hash"]
                continue
            errors = list(entry_validator.iter_errors(entry))
            if errors:
                raise PlanFileError("planfile.registry", f"{type_name}: {errors[0].message[:200]}")
            if entry.get("type") != type_name:
                raise PlanFileError("planfile.registry", f"{type_name}: the entry is {entry.get('type')!r}")
            self.index[type_name] = item["entry_hash"]
            self._entries[type_name] = dict(entry)

    @classmethod
    def from_plan(cls, artifact: Mapping[str, Any]) -> dict[str, EmbeddedRegistry]:
        by_ns: dict[str, dict[str, Any]] = {}
        for type_name, item in (artifact.get("registry") or {}).items():
            by_ns.setdefault(type_name.split(":", 1)[0], {})[type_name] = item
        roots = (artifact.get("inputs") or {}).get("registries") or {}
        out = {}
        for ns, items in sorted(by_ns.items()):
            if ns not in roots:
                raise PlanFileError("planfile.registry", f"entries of namespace {ns!r}, which the plan does not pin")
            out[ns] = cls(ns, roots[ns], items)
        return out

    def _function(self, ref: str, entry: Mapping[str, Any]) -> dict[str, Any]:
        errors = list(function_validator().iter_errors(entry))
        if errors:
            raise PlanFileError("planfile.registry", f"{ref}: {errors[0].message[:200]}")
        if entry.get("function") != ref:
            raise PlanFileError("planfile.registry", f"{ref}: the entry is {entry.get('function')!r}")
        broken = function_rules(entry, ns=self.ns)
        if broken:
            raise PlanFileError("planfile.registry", broken[0][1])
        return dict(entry)

    def __contains__(self, type_name: str) -> bool:
        return type_name in self._entries

    def functions(self) -> list[str]:
        """The function refs whose entries the plan embeds, sorted."""
        return sorted(self._functions)

    def embedded_function(self, ref: str) -> dict[str, Any]:
        """The embedded entry of function ``ref`` (``RegistryError`` when the plan has none)."""
        try:
            return self._functions[ref]
        except KeyError:
            raise RegistryError.one("registry.unknown_function", f"{ref} is not embedded in the plan") from None

    def types(self) -> list[str]:
        return sorted(self._entries)

    def entry(self, type_name: str) -> dict[str, Any]:
        try:
            return self._entries[type_name]
        except KeyError:
            raise PlanFileError("planfile.registry", f"{type_name} is not embedded in the plan") from None
