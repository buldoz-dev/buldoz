"""Keys, encrypted fields, whole-state encryption, redaction (15; step 14).

Plan: docs/plan/step14-secrets.md.

Keys live in the store's ``meta`` (03, 15 § Keys), always wrapped:

- ``meta.hmac_keys``: store-wide HMAC keys ``{key_id, kek, wrapped, status,
  created_at, retired_at?}``. Every HMAC the engine persists (given secrets,
  write-only inputs, the ``h`` of encrypted fields) uses the active one.
- ``meta.encryption``: ``{mode: fields|full, kek, keys: [{key_id, stack,
  kek, wrapped, status, created_at, retired_at?}]}``: one AES-256 data key
  per stack, so decrypt rights can be granted per stack (SC-10).

A key-encryption key (KEK) is named by a URI:

- ``kms:[<backend>@]<key uri>``: wrapped/unwrapped by the provider of that
  backend (``Extension.WrapKey``/``UnwrapKey``, ``secrets`` phase) with an
  encryption context ``{store, stack, purpose}`` — what IAM conditions such
  as ``kms:EncryptionContext:stack`` grant on. The HMAC key's context names
  stack ``*`` (store-wide).
- ``passphrase:argon2id:<salt>``: local stores (SQLite); the passphrase is
  ``settings["encryption"]["passphrase"]`` or ``BULDOZ_PASSPHRASE``.

Plaintext keys are held in memory only (a ``Keys`` instance lives for one
run or one command) and never written anywhere.

Encrypted field (15 § Encrypted field)::

    {"$t": "enc", "k": data key id, "v": b64(nonce ‖ ciphertext ‖ tag),
     "hk": hmac key id, "h": HMAC(JCS(value))}

AES-256-GCM, 96-bit random nonce, associated data ``JCS(aad)`` where the
caller passes ``[store_id, stack, address, path]`` for row fields: a
ciphertext copied to another row, path or stack fails to decrypt. Diffing
compares ``h`` and never decrypts.
"""

from __future__ import annotations

import base64
import hashlib
import hmac as _hmac
import json
import os
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, quote_plus

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from buldoz_core.jcs import canonicalize

__all__ = [
    "EncryptionError",
    "Keys",
    "PassphraseKek",
    "ProviderKek",
    "Redactor",
    "SealedStore",
    "enc_fields",
    "LEGACY_HMAC",
    "dev_hmac_key",
    "harden_process",
    "is_enc",
    "new_passphrase_kek",
    "reencrypt",
]


class EncryptionError(Exception):
    """A key or ciphertext problem. ``code``: ``keys_missing`` (no key for
    this stack/store, and none may be created here), ``denied`` (no decrypt
    rights: the ``secrets`` phase is absent or refused), ``corrupt`` (a
    ciphertext does not match its associated data), ``key_in_use``,
    ``unknown_key``, ``no_kek``, ``kek_not_allowed`` (a key record names a
    KEK the project does not trust)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(ts: str) -> datetime:
    """A UTC timestamp, with or without fractions of a second (key records
    have them; run records, ``execute._iso``, do not)."""
    for form in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(ts, form).replace(tzinfo=UTC)
        except ValueError:
            continue
    raise ValueError(f"not a UTC timestamp: {ts!r}")


def is_enc(value: Any) -> bool:
    return isinstance(value, Mapping) and value.get("$t") == "enc"


# --------------------------------------------------------------------------- KEKs


class PassphraseKek:
    """``passphrase:argon2id:<b64 salt>``: AES-256-GCM under an Argon2id key
    derived from the passphrase (local stores, 15 § Keys)."""

    scheme = "passphrase"

    def __init__(self, passphrase: str | None):
        self._passphrase = passphrase
        self._derived: dict[str, bytes] = {}
        self._lock = threading.Lock()

    def _key(self, kek: str) -> bytes:
        if not self._passphrase:
            raise EncryptionError("denied", f"the store keys are wrapped by a passphrase ({kek}): set "
                                            "BULDOZ_PASSPHRASE (or settings encryption.passphrase)")
        parts = kek.split(":")
        if len(parts) != 3 or parts[1] != "argon2id":
            raise EncryptionError("no_kek", f"unsupported passphrase KEK {kek!r} (passphrase:argon2id:<salt>)")
        with self._lock:
            if kek not in self._derived:
                from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

                kdf = Argon2id(salt=base64.b64decode(parts[2]), length=32, iterations=3, lanes=4,
                               memory_cost=64 * 1024)
                self._derived[kek] = kdf.derive(self._passphrase.encode("utf-8"))
            return self._derived[kek]

    def wrap(self, kek: str, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        nonce = os.urandom(12)
        return nonce + AESGCM(self._key(kek)).encrypt(nonce, plaintext, canonicalize(dict(context)))

    def unwrap(self, kek: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        try:
            return AESGCM(self._key(kek)).decrypt(wrapped[:12], wrapped[12:], canonicalize(dict(context)))
        except InvalidTag:
            raise EncryptionError("denied", f"{kek}: wrong passphrase, or the wrapped key was altered") from None


def new_passphrase_kek() -> str:
    """A fresh ``passphrase:argon2id:<salt>`` KEK URI (the salt is not secret)."""
    return "passphrase:argon2id:" + base64.b64encode(os.urandom(16)).decode()


class ProviderKek:
    """``kms:[<backend>@]<uri>``: wrap/unwrap through the provider of the
    backend (``secrets`` phase, 10). ``auth`` is the run's ``PhaseAuth``."""

    scheme = "kms"

    def __init__(self, auth: Any):
        self._auth = auth

    def _target(self, kek: str) -> tuple[str, str]:
        _, _, rest = kek.partition(":")
        backend, at, uri = rest.partition("@")
        if at:
            return backend, uri
        aws = sorted(b for b, spec in self._auth.backends.items() if spec.get("kind") == "aws")
        if len(aws) == 1:
            return aws[0], rest
        raise EncryptionError("no_kek", f"{kek}: name the backend serving this key (kms:<backend>@<key>)")

    def _call(self, kek: str, fn: str, blob: bytes, context: Mapping[str, str]) -> bytes:
        from .backend import ProviderError

        backend_id, uri = self._target(kek)
        if backend_id not in self._auth.backends:
            raise EncryptionError("no_kek", f"{kek}: backend {backend_id!r} is not configured")
        try:
            self._auth.ensure(backend_id, "secrets")
            client, config = self._auth._client(backend_id)
            if fn == "wrap":
                return client.wrap_key(backend_id, config, key_uri=uri, plaintext=blob, context=dict(context))
            return client.unwrap_key(backend_id, config, key_uri=uri, wrapped=blob, context=dict(context))
        except ProviderError as exc:
            raise EncryptionError("denied", f"{kek} ({backend_id}, secrets phase): {exc.error_class}: "
                                            f"{exc.message}") from None
        except Exception as exc:  # noqa: BLE001 - credentials refused, identity mismatch
            if isinstance(exc, EncryptionError):
                raise
            raise EncryptionError("denied", f"{kek} ({backend_id}, secrets phase): {exc}") from None

    def wrap(self, kek: str, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        return self._call(kek, "wrap", plaintext, context)

    def unwrap(self, kek: str, wrapped: bytes, context: Mapping[str, str]) -> bytes:
        return self._call(kek, "unwrap", wrapped, context)


# --------------------------------------------------------------------------- keyless stores


# The public HMAC key of stores created before ``meta.dev_hmac_key`` existed
# (and of plans made on them before their first writing run). Anyone can test
# guesses against HMACs made with it: kept only to compare what such stores hold.
LEGACY_HMAC = ("plan", b"buldoz-plan-hmac")


def dev_hmac_key(store: Any, *, create: bool) -> tuple[str, bytes] | None:
    """The HMAC key of a store without store keys (no KEK, 15 § Prototype
    decisions): ``meta.dev_hmac_key``, random per store, created by `state
    init` (and here, with ``create``, for a store made before it existed).
    None when the store has none and none may be created (a plan)."""
    from buldoz_store.api import Conflict, new_dev_hmac_key

    for _ in range(10):
        meta, version = store.meta()
        record = meta.get("dev_hmac_key")
        if record:
            return record["key_id"], base64.b64decode(record["key"])
        if not create:
            return None
        try:
            store.put_meta({**meta, "dev_hmac_key": new_dev_hmac_key()}, version)
        except Conflict:
            continue
    raise EncryptionError("corrupt", "meta keeps changing while creating the store's HMAC key")


# --------------------------------------------------------------------------- keys


def _fresh(meta: Mapping[str, Any]) -> bool:
    """No key was ever created in this store."""
    return not meta.get("hmac_keys") and not (meta.get("encryption") or {}).get("keys")


def _fix_mode(meta: dict[str, Any], mode: str | None, kek: str | None,
              stacks: Callable[[], list[str]] | None = None) -> None:
    """Creating the first key records the store's mode and KEK (15 § mode:
    fixed once; `state init` defaults to ``fields``)."""
    if not _fresh(meta):
        return
    enc = meta.setdefault("encryption", {"keys": []})
    if mode:
        enc["mode"] = mode
    enc.setdefault("mode", "fields")
    if kek:
        enc["kek"] = kek
    _mark_plaintext_stacks(enc, stacks)


def _mark_plaintext_stacks(enc: dict[str, Any], stacks: Callable[[], list[str]] | None) -> None:
    """``mode: full`` coming into force: from now on a stack's rows, journal,
    exports and readers must be sealed, except in the stacks that already
    hold plaintext ones (``plaintext_stacks``, until `bdz state rekey`)."""
    if enc.get("mode") == "full" and "plaintext_stacks" not in enc:
        enc["plaintext_stacks"] = sorted(stacks()) if stacks is not None else []


class Keys:
    """The keys of one store for one run or command.

    ``keks``: scheme -> KEK implementation (``passphrase``, ``kms``).
    ``kek``: the KEK URI new keys are wrapped with (``settings.encryption.kek``,
    else ``meta.encryption.kek``). ``create``: whether missing keys may be
    created (False under a read-only store: a plan creates nothing).
    ``secrets``: False for ``--no-secrets`` (10): no key is unwrapped at all,
    not even the HMAC key (15 § Plan without secrets).

    ``allowed_keks`` (``[store] keks`` of ``buldoz.toml``, 13): the KEK URIs
    this project trusts. ``meta`` is written by whoever can write the store,
    so a ``kms:`` KEK named only there (a planted key record, or a planted
    ``encryption.kek`` new keys would be wrapped with) is refused unless it
    is ``kek`` or listed here. Passphrase KEKs are always accepted: their
    wrapping is authenticated by the passphrase, which ``meta`` never holds."""

    def __init__(self, store: Any, store_id: str, *, keks: Mapping[str, Any], kek: str | None = None,
                 mode: str | None = None, create: bool = True, secrets: bool = True,
                 allowed_keks: Iterable[str] = ()):
        self.store = store
        self.store_id = store_id
        self.keks = dict(keks)
        self._kek = kek
        self._mode = mode
        self.create = create
        self.secrets = secrets
        self.allowed_keks = frozenset(allowed_keks)
        self._plain: dict[str, bytes] = {}  # key id -> plaintext key (memory only)
        self._lock = threading.RLock()
        self._cached: tuple[dict[str, Any], int] | None = None

    # ---- meta

    def _meta(self) -> tuple[dict[str, Any], int]:
        """``meta``, read once per ``Keys`` (one run or command); refreshed by
        every key update made here."""
        with self._lock:
            if self._cached is None:
                self._cached = self.store.meta()
            return self._cached

    def refresh(self) -> None:
        with self._lock:
            self._cached = None

    @property
    def configured(self) -> bool:
        meta, _ = self._meta()
        return bool(self._kek or meta.get("hmac_keys") or (meta.get("encryption") or {}).get("keys"))

    @property
    def mode(self) -> str:
        meta, _ = self._meta()
        if self._mode and _fresh(meta):  # the mode is fixed by the first key (15 § mode)
            return self._mode
        return (meta.get("encryption") or {}).get("mode") or self._mode or "fields"

    def plaintext_stacks(self) -> frozenset[str] | None:
        """``mode: full``: the stacks whose plaintext rows (written before
        the mode came into force) are still accepted; None for a store made
        full before this list existed (every stack, until rekeyed)."""
        meta, _ = self._meta()
        listed = (meta.get("encryption") or {}).get("plaintext_stacks")
        return None if listed is None else frozenset(listed)

    def resealed(self, stack: str) -> None:
        """`bdz state rekey` sealed everything of ``stack``: its plaintext is
        no longer accepted."""
        def change(meta: dict[str, Any]) -> None:
            enc = meta.setdefault("encryption", {})
            listed = enc.get("plaintext_stacks")
            if listed is None:
                listed = self.store.list_stacks()
            enc["plaintext_stacks"] = sorted(set(listed) - {stack})
        self._update_meta(change)

    def kek(self) -> str:
        meta, _ = self._meta()
        kek = self._kek or (meta.get("encryption") or {}).get("kek")
        if not kek:
            raise EncryptionError("no_kek", "no key-encryption key configured (settings encryption.kek)")
        return self._trusted(kek)

    def _trusted(self, kek: str) -> str:
        """``kek`` if this project trusts it (see ``allowed_keks``)."""
        if kek.split(":", 1)[0] == "passphrase" or kek == self._kek or kek in self.allowed_keks:
            return kek
        raise EncryptionError("kek_not_allowed",
                              f"the store names KEK {kek!r}, which this project does not trust: list it in "
                              "buldoz.toml [store] keks if it is yours (a key record naming another KEK may "
                              "have been planted by whoever can write the store)")

    def _impl(self, kek: str) -> Any:
        scheme = kek.split(":", 1)[0]
        impl = self.keks.get(scheme)
        if impl is None:
            raise EncryptionError("no_kek", f"no implementation for KEK scheme {scheme!r}")
        return impl

    def _context(self, stack: str, purpose: str, key_id: str) -> dict[str, str]:
        return {"store": self.store_id, "stack": stack, "purpose": purpose, "key_id": key_id}

    def _update_meta(self, change: Callable[[dict[str, Any]], Any]) -> Any:
        """CAS loop on ``meta`` (another writer may race us)."""
        from buldoz_store.api import Conflict, Denied

        for _ in range(20):
            meta, version = self.store.meta()
            meta = json.loads(json.dumps(meta))
            result = change(meta)
            try:
                new_version = self.store.put_meta(meta, version)
            except Conflict:
                continue
            except Denied as exc:
                raise EncryptionError("keys_missing", f"keys must be created first (`bdz state keys init`): {exc}"
                                      ) from None
            with self._lock:
                self._cached = (meta, new_version if isinstance(new_version, int) else version + 1)
            return result
        raise EncryptionError("corrupt", "meta keeps changing under the key update")

    def init(self, *, mode: str = "fields", stacks: Iterable[str] = ()) -> None:
        """``bdz state keys init``: record the mode and KEK, create the HMAC key
        and the data keys of ``stacks``."""
        kek = self.kek()

        def change(meta: dict[str, Any]) -> None:
            enc = meta.setdefault("encryption", {"mode": mode, "keys": []})
            enc.setdefault("keys", [])
            enc["mode"] = enc.get("mode") or mode
            enc["kek"] = kek
            _mark_plaintext_stacks(enc, self.store.list_stacks)
        self._update_meta(change)
        self.hmac_key(create=True)
        for stack in stacks:
            self.active_data_key(stack, create=True)

    # ---- unwrap / wrap

    def _unwrap(self, record: Mapping[str, Any], stack: str, purpose: str) -> bytes:
        if not self.secrets:
            raise EncryptionError("denied", "no secrets phase (--no-secrets): keys are not unwrapped")
        key_id = record["key_id"]
        with self._lock:
            if key_id in self._plain:
                return self._plain[key_id]
        kek = self._trusted(record["kek"])
        plain = self._impl(kek).unwrap(kek, base64.b64decode(record["wrapped"]), self._context(stack, purpose, key_id))
        with self._lock:
            self._plain[key_id] = plain
        return plain

    def _new_record(self, key_id: str, stack: str, purpose: str) -> tuple[dict[str, Any], bytes]:
        if not self.secrets:
            raise EncryptionError("denied", "no secrets phase (--no-secrets): keys are not created")
        kek = self.kek()
        plain = os.urandom(32)
        wrapped = self._impl(kek).wrap(kek, plain, self._context(stack, purpose, key_id))
        record = {"key_id": key_id, "kek": kek, "wrapped": base64.b64encode(wrapped).decode(),
                  "status": "active", "created_at": _now()}
        if purpose == "data-key":
            record["stack"] = stack
        else:
            record["location"] = "meta"  # 03: a KMS-encrypted blob, never the key
        return record, plain

    # ---- HMAC keys

    def hmac_key(self, create: bool | None = None) -> tuple[str, bytes] | None:
        """The active HMAC key, created when missing and allowed. None when
        none exists and none may be created (no KEK configured)."""
        create = self.create if create is None else create
        meta, _ = self._meta()
        active = [k for k in meta.get("hmac_keys") or [] if k.get("status") == "active"]
        if active:
            return active[-1]["key_id"], self._unwrap(active[-1], "*", "hmac-key")
        if not create or not (self._kek or (meta.get("encryption") or {}).get("kek")):
            if meta.get("hmac_keys"):
                raise EncryptionError("keys_missing", "no active HMAC key")
            return None
        created: dict[str, Any] = {}

        def change(meta: dict[str, Any]) -> tuple[str, bytes]:
            created.clear()  # a retry after a lost CAS race: the winner's key, if any, is the key
            _fix_mode(meta, self._mode, self._kek, self.store.list_stacks)
            keys = meta.setdefault("hmac_keys", [])
            live = [k for k in keys if k.get("status") == "active"]
            if live:
                return live[-1]["key_id"], b""
            record, plain = self._new_record(_next_key_id(keys, "hmac-key-"), "*", "hmac-key")
            keys.append(record)
            # ◆ (DX audit E2) the store's clear development key is used no more:
            # kept, it would leave the HMACs made under it testable by any reader
            meta.pop("dev_hmac_key", None)
            created[record["key_id"]] = plain
            return record["key_id"], plain
        key_id, plain = self._update_meta(change)
        if key_id in created:
            with self._lock:
                self._plain[key_id] = created[key_id]
            return key_id, created[key_id]
        return self.hmac_key(create=False)

    def hmac_key_by_id(self, key_id: str) -> bytes:
        meta, _ = self._meta()
        for record in meta.get("hmac_keys") or []:
            if record["key_id"] == key_id:
                return self._unwrap(record, "*", "hmac-key")
        raise EncryptionError("unknown_key", f"no HMAC key {key_id!r}")

    def hmac(self, value: Any, key: tuple[str, bytes] | None = None) -> tuple[str, str]:
        key = key or self.hmac_key()
        if key is None:
            raise EncryptionError("keys_missing", "no HMAC key")
        return key[0], _hmac.new(key[1], canonicalize(value), hashlib.sha256).hexdigest()

    # ---- data keys

    def _data_records(self, stack: str) -> list[dict[str, Any]]:
        meta, _ = self._meta()
        return [k for k in (meta.get("encryption") or {}).get("keys") or [] if k.get("stack") == stack]

    def active_data_key(self, stack: str, create: bool | None = None) -> tuple[str, bytes]:
        create = self.create if create is None else create
        active = [k for k in self._data_records(stack) if k.get("status") == "active"]
        if active:
            return active[-1]["key_id"], self._unwrap(active[-1], stack, "data-key")
        if not create:
            raise EncryptionError("keys_missing", f"stack {stack!r} has no data key (`bdz state keys init`)")
        created: dict[str, bytes] = {}

        def change(meta: dict[str, Any]) -> str:
            # a retry after a lost CAS race forgets the key it made: when the
            # winner already created this stack's key, that one is the key (else
            # a field would be sealed under a key no one can unwrap)
            created.clear()
            _fix_mode(meta, self._mode, self._kek, self.store.list_stacks)
            enc = meta.setdefault("encryption", {"mode": self._mode or "fields", "keys": []})
            keys = enc.setdefault("keys", [])
            live = [k for k in keys if k.get("stack") == stack and k.get("status") == "active"]
            if live:
                return live[-1]["key_id"]
            record, plain = self._new_record(_next_key_id(keys, f"{stack}-key-"), stack, "data-key")
            keys.append(record)
            created[record["key_id"]] = plain
            return record["key_id"]
        key_id = self._update_meta(change)
        if key_id in created:
            with self._lock:
                self._plain[key_id] = created[key_id]
            return key_id, created[key_id]
        return self.active_data_key(stack, create=False)

    def data_key(self, stack: str, key_id: str) -> bytes:
        for record in self._data_records(stack):
            if record["key_id"] == key_id:
                return self._unwrap(record, stack, "data-key")
        raise EncryptionError("unknown_key", f"no data key {key_id!r} for stack {stack!r}")

    def key_status(self, key_id: str) -> str | None:
        meta, _ = self._meta()
        for record in [*((meta.get("encryption") or {}).get("keys") or []), *(meta.get("hmac_keys") or [])]:
            if record["key_id"] == key_id:
                return record.get("status")
        return None

    # ---- fields

    def encrypt(self, stack: str, aad: list[Any], value: Any) -> dict[str, Any]:
        key_id, key = self.active_data_key(stack)
        nonce = os.urandom(12)
        blob = nonce + AESGCM(key).encrypt(nonce, canonicalize(value), canonicalize(aad))
        hk, h = self.hmac(value)
        return {"$t": "enc", "k": key_id, "v": base64.b64encode(blob).decode(), "hk": hk, "h": h}

    def decrypt(self, stack: str, aad: list[Any], field: Mapping[str, Any]) -> Any:
        key = self.data_key(stack, field["k"])
        blob = base64.b64decode(field["v"])
        try:
            plain = AESGCM(key).decrypt(blob[:12], blob[12:], canonicalize(aad))
        except InvalidTag:
            raise EncryptionError("corrupt", "the encrypted field does not belong here (associated data "
                                             "mismatch: copied from another row, path or stack?)") from None
        return json.loads(plain)

    def encrypt_blob(self, stack: str, aad: list[Any], payload: Any) -> dict[str, Any]:
        """Whole-payload encryption (``mode: full``): no HMAC (nothing diffs it)."""
        key_id, key = self.active_data_key(stack)
        nonce = os.urandom(12)
        blob = nonce + AESGCM(key).encrypt(nonce, canonicalize(payload), canonicalize(aad))
        return {"$t": "enc", "k": key_id, "v": base64.b64encode(blob).decode()}

    # ---- rotation (15 § Keys)

    def rotate(self, stack: str | None = None) -> str:
        """``bdz state keys rotate``: a new active key (data key of ``stack``,
        or the HMAC key when None); the previous one becomes ``retired``."""
        created: dict[str, bytes] = {}

        def change(meta: dict[str, Any]) -> str:
            if stack is None:
                keys = meta.setdefault("hmac_keys", [])
                record, plain = self._new_record(_next_key_id(keys, "hmac-key-"), "*", "hmac-key")
            else:
                enc = meta.setdefault("encryption", {"mode": self._mode or "fields", "keys": []})
                keys = enc.setdefault("keys", [])
                record, plain = self._new_record(_next_key_id(keys, f"{stack}-key-"), stack, "data-key")
            for k in keys:
                if k.get("status") == "active" and (stack is None or k.get("stack") == stack):
                    k["status"] = "retired"
                    k["retired_at"] = _now()
            keys.append(record)
            created[record["key_id"]] = plain
            return record["key_id"]
        key_id = self._update_meta(change)
        with self._lock:
            self._plain[key_id] = created[key_id]
        return key_id

    def delete(self, key_id: str, *, plan_max_age_s: float = 7 * 86400, now: datetime | None = None,
               noncurrent_retention_s: float = 0.0) -> None:
        """``bdz state keys delete``: refused while anything may still
        reference the key (15 § Keys): a row or journal entry (scan), a run
        started before the rotation and still running, a plan artifact
        created before the rotation and not yet expired, S3 noncurrent
        versions younger than the retention."""
        meta, _ = self._meta()
        records = [*((meta.get("encryption") or {}).get("keys") or []), *(meta.get("hmac_keys") or [])]
        record = next((r for r in records if r["key_id"] == key_id), None)
        if record is None:
            raise EncryptionError("unknown_key", f"no key {key_id!r}")
        if record.get("status") == "active":
            raise EncryptionError("key_in_use", f"{key_id} is active: rotate first")
        # full mode: the HMACs and the fields' keys are inside the sealed
        # payloads, and a run's started_at too: read them through the view
        view = SealedStore(self.store, self, self.store_id) if self.mode == "full" else None
        users = key_references(self.store, key_id, view=view)
        if users:
            raise EncryptionError("key_in_use", f"{key_id} is still referenced by {users[0]}"
                                  + (f" and {len(users) - 1} more" if len(users) > 1 else "")
                                  + " (`bdz state rekey` re-encrypts them)")
        retired = _parse(record["retired_at"]) if record.get("retired_at") else None
        now = now or datetime.now(UTC)
        if retired is not None:
            age = (now - retired).total_seconds()
            if age < plan_max_age_s:
                raise EncryptionError("key_in_use", f"{key_id} was retired {int(age)} s ago: plan artifacts "
                                      f"made before may still use it (plans expire after {int(plan_max_age_s)} s)")
            if age < noncurrent_retention_s:
                raise EncryptionError("key_in_use", f"{key_id}: S3 noncurrent object versions younger than the "
                                      "retention may still use it")
            for stack in self.store.list_stacks():
                for entry in _running_runs(view or self.store, stack):
                    started = entry.get("started_at")
                    if not started or _parse(started) < retired:  # unknown: may have used it
                        raise EncryptionError("key_in_use", f"{key_id}: run {entry['run_id']} started before the "
                                              "rotation and is still running")

        def change(meta: dict[str, Any]) -> None:
            enc = meta.get("encryption") or {}
            enc["keys"] = [k for k in enc.get("keys") or [] if k["key_id"] != key_id]
            meta["hmac_keys"] = [k for k in meta.get("hmac_keys") or [] if k["key_id"] != key_id]
        self._update_meta(change)
        with self._lock:
            self._plain.pop(key_id, None)


def _next_key_id(records: list[dict[str, Any]], prefix: str) -> str:
    """``<prefix><n>`` with ``n`` above every id of that form in ``records``:
    never an id already in use (counting records would reuse the highest one
    once a lower key is deleted; lookups by id would then find the retired
    key). A deleted key's number may come back only if it was the highest."""
    numbers = [int(m.group(1)) for r in records
               if (m := re.fullmatch(re.escape(prefix) + r"(\d+)", str(r.get("key_id", ""))))]
    return f"{prefix}{max(numbers, default=0) + 1}"


def _running_runs(store: Any, stack: str) -> list[dict[str, Any]]:
    """Runs of ``stack`` still ``running``: found through their open journal entries."""
    seen: dict[str, dict[str, Any]] = {}
    for entry in store.open_journal(stack):
        run_id = entry.get("run_id")
        if run_id and run_id not in seen:
            try:
                run = store.get_run(run_id)
            except Exception:  # noqa: BLE001
                continue
            if run.get("status") == "running":
                seen[run_id] = run
    return list(seen.values())


def _key_ids(value: Any, out: set[str]) -> set[str]:
    if isinstance(value, list):
        for v in value:
            _key_ids(v, out)
    elif isinstance(value, Mapping):
        if value.get("$t") in ("enc", "hmac"):
            for name in ("k", "hk"):
                if isinstance(value.get(name), str):
                    out.add(value[name])
        for v in value.values():
            _key_ids(v, out)
    return out


def key_references(store: Any, key_id: str, *, view: Any = None) -> list[str]:
    """``stack/address`` of every row, open journal entry, export set and
    readers entry naming ``key_id``. ``view`` (``mode: full``, a
    ``SealedStore``): the same read decrypted as well, since the HMACs and
    field keys are inside the sealed payloads (the raw read sees the keys
    sealing them); refused (``denied``) where it cannot be decrypted."""
    users = _references(store, key_id)
    if view is not None:
        users += [u for u in _references(view, key_id, opened=True) if u not in users]
    return users


def _references(store: Any, key_id: str, *, opened: bool = False) -> list[str]:
    def check(what: str, value: Any) -> None:
        if opened and isinstance(value, Mapping) and value.get("$sealed"):
            raise EncryptionError("denied", f"{what}: no decrypt rights, its key references cannot be checked")

    users = []
    for stack in store.list_stacks():
        for row in store.list_resources(stack, include_gone=True):
            check(f"{stack}/{row.address}", row.data)
            if key_id in _key_ids(row.data, set()):
                users.append(f"{stack}/{row.address}")
        for entry in store.open_journal(stack):
            check(f"journal {entry.get('run_id')}#{entry.get('seq')}", entry)
            if key_id in _key_ids(entry, set()):
                users.append(f"journal {entry.get('run_id')}#{entry.get('seq')}")
        if key_id in _key_ids(store.get_exports(stack)[0], set()):
            users.append(f"{stack} exports")
        for consumer, entries in store.list_readers(stack).items():
            if key_id in _key_ids(entries, set()):
                users.append(f"{stack} readers of {consumer}")
    return users


def enc_fields(value: Any, path: tuple = ()) -> list[tuple[tuple, Mapping[str, Any]]]:
    """(path, field) of every encrypted field in ``value``."""
    if is_enc(value):
        return [(path, value)]
    if isinstance(value, list):
        return [x for i, v in enumerate(value) for x in enc_fields(v, path + (i,))]
    if isinstance(value, Mapping):
        return [x for k, v in value.items() for x in enc_fields(v, path + (k,))]
    return []


def reencrypt(keys: Keys, data: Mapping[str, Any], *, store_id: str, src: tuple[str, str], dst: tuple[str, str],
              only_retired: bool = False) -> dict[str, Any]:
    """Row data with every ``enc`` field under ``observed``/``applied_inputs``
    re-encrypted for ``dst`` (stack, address) — a move (15 § Keys: the
    associated data names stack and address) — or, with ``only_retired``,
    those under a retired key re-encrypted in place (rotation)."""
    out = json.loads(json.dumps(data))

    def walk(value: Any, path: tuple, column: str) -> Any:
        if is_enc(value):
            if only_retired and keys.key_status(value["k"]) == "active":
                return value
            plain = keys.decrypt(src[0], [store_id, src[0], src[1], [column, *path]], value)
            return keys.encrypt(dst[0], [store_id, dst[0], dst[1], [column, *path]], plain)
        if isinstance(value, list):
            return [walk(v, path + (i,), column) for i, v in enumerate(value)]
        if isinstance(value, dict):
            return {k: walk(v, path + (k,), column) for k, v in value.items()}
        return value

    for column in ("observed", "applied_inputs"):
        if isinstance(out.get(column), dict):
            out[column] = walk(out[column], (), column)
    return out


# --------------------------------------------------------------------------- redaction (15 § Redaction)


class Redactor:
    """Every sensitive plaintext of a run, replaced by ``(sensitive)`` in
    anything persisted or printed — with its base64, URL-encoded and
    JSON-escaped forms. Values shorter than 6 characters are not
    substring-redacted (15)."""

    MIN = 6
    MARK = "(sensitive)"

    def __init__(self) -> None:
        self._forms: set[str] = set()
        self._pattern: re.Pattern[str] | None = None
        self._lock = threading.Lock()

    def add(self, value: Any) -> None:
        if value is None or isinstance(value, bool):
            return
        if isinstance(value, (dict, list)):
            for leaf in _leaves(value):
                self.add(leaf)
            text = json.dumps(value, separators=(",", ":"), sort_keys=True)
        elif isinstance(value, bytes):
            text = value.decode("utf-8", "replace")
        else:
            text = str(value)
        if len(text) < self.MIN:
            return
        raw = text.encode("utf-8")
        forms = {
            text,
            json.dumps(text)[1:-1],
            quote(text, safe=""),
            quote_plus(text),
            base64.b64encode(raw).decode(),
            base64.b64encode(raw).decode().rstrip("="),
            base64.urlsafe_b64encode(raw).decode(),
            base64.urlsafe_b64encode(raw).decode().rstrip("="),
        }
        with self._lock:
            before = len(self._forms)
            self._forms |= {f for f in forms if len(f) >= self.MIN}
            if len(self._forms) != before:
                self._pattern = None

    def __bool__(self) -> bool:
        return bool(self._forms)

    def text(self, value: str) -> str:
        with self._lock:
            if not self._forms:
                return value
            if self._pattern is None:
                self._pattern = re.compile("|".join(re.escape(f) for f in sorted(self._forms, key=len, reverse=True)))
            pattern = self._pattern
        return pattern.sub(self.MARK, value)

    def __call__(self, value: Any) -> Any:
        """``value`` with every string (keys too) redacted, recursively."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self(v) for v in value)
        if isinstance(value, dict):
            return {self(k) if isinstance(k, str) else k: self(v) for k, v in value.items()}
        return value


def _leaves(value: Any) -> Iterable[Any]:
    if isinstance(value, dict):
        for v in value.values():
            yield from _leaves(v)
    elif isinstance(value, list):
        for v in value:
            yield from _leaves(v)
    else:
        yield value


# --------------------------------------------------------------------------- process hygiene


def harden_process(*, dumpable: bool = True) -> None:
    """15 § Process hygiene: no core dumps (``RLIMIT_CORE = 0``, inherited by
    provider processes started afterwards) and, with ``dumpable``, the
    process marked non-dumpable (``PR_SET_DUMPABLE = 0``, Linux: no core,
    no ptrace by same-uid processes). Best effort: never fails."""
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, ValueError, OSError):
        pass
    if dumpable and os.name == "posix":
        try:
            import ctypes

            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE = 4
        except (OSError, AttributeError):
            pass


# --------------------------------------------------------------------------- whole-state encryption (15 § mode: full)

_ROW_PLAIN = ("pid", "status", "move")
_JOURNAL_PLAIN = ("run_id", "seq", "stack", "address", "status")
_RUN_PLAIN = ("run_id", "stack", "status", "plan_hash")


class SealedStore:
    """A store in ``mode: full`` (15): row payloads, journal entries, run
    records, exports and readers are stored as one ``enc`` blob under the
    stack's data key; only what indexing and fencing need stays in plaintext
    (rows: ``pid``, ``status``, ``move``; journal: run id, seq, stack,
    address, status; runs: run id, stack, status, plan hash).

    Reads decrypt transparently; without decrypt rights (``keys.secrets``
    False, or the KEK refuses) rows come back sealed — ``{pid, status,
    "$sealed": true}`` — so ``state list`` shows addresses only, and writes
    are refused.

    A row, journal entry, export set or readers entry stored **without** its
    sealed payload is refused (``corrupt``): whoever can write the store must
    not be able to slip in plaintext the engine would act on. Only stacks
    holding plaintext from before the mode came into force
    (``encryption.plaintext_stacks``) are read as they are, until `bdz state
    rekey` seals them. Run records are read either way (nothing is acted on
    from them but a plan hash)."""

    def __init__(self, store: Any, keys: Keys, store_id: str):
        self._store = store
        self._keys = keys
        self._store_id = store_id
        self._plaintext_ok = keys.plaintext_stacks()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    # ---- helpers

    def _seal(self, stack: str, aad: list[Any], payload: dict[str, Any], plain: tuple[str, ...]) -> dict[str, Any]:
        out = {k: payload[k] for k in plain if k in payload}
        rest = {k: v for k, v in payload.items() if k not in plain}
        out["$p"] = self._keys.encrypt_blob(stack, aad, rest)
        return out

    def _plaintext(self, stack: str, what: str) -> None:
        if self._plaintext_ok is not None and stack not in self._plaintext_ok:
            raise EncryptionError("corrupt", f"{what} of stack {stack!r} is stored in plaintext in a `full` mode "
                                             "store (written outside Buldoz?): refused")

    def _open(self, stack: str, aad: list[Any], stored: Mapping[str, Any], *, lenient: bool = False
              ) -> dict[str, Any]:
        if "$p" not in stored:
            if not lenient:
                self._plaintext(stack, "/".join(map(str, aad[2:])))
            return dict(stored)  # written before full mode: plaintext
        try:
            rest = self._keys.decrypt(stack, aad, stored["$p"])
        except EncryptionError as exc:
            if exc.code == "corrupt":
                raise
            out = {k: v for k, v in stored.items() if k != "$p"}
            out["$sealed"] = True
            return out
        return {**{k: v for k, v in stored.items() if k != "$p"}, **rest}

    def _row(self, row: Any) -> Any:
        from buldoz_store.api import Row

        data = self._open(row.stack, [self._store_id, row.stack, row.address], row.data)
        return Row(row.stack, row.address, data, row.row_version, row.content_version)

    # ---- resources

    def list_resources(self, stack: str, subtree: str = "", include_gone: bool = False) -> list[Any]:
        return [self._row(r) for r in self._store.list_resources(stack, subtree, include_gone)]

    def get_resource(self, stack: str, address: str) -> Any:
        return self._row(self._store.get_resource(stack, address))

    def find_by_pid(self, pid: str, include_gone: bool = False) -> list[Any]:
        return [self._row(r) for r in self._store.find_by_pid(pid, include_gone)]

    def put_resource(self, stack: str, address: str, data: dict[str, Any], expected_version: int | None,
                     fence: int, observation_only: bool = False) -> Any:
        if data.get("$sealed"):
            raise EncryptionError("denied", f"{stack}/{address}: cannot write a row read without decrypt rights")
        sealed = self._seal(stack, [self._store_id, stack, address], data, _ROW_PLAIN)
        row = self._store.put_resource(stack, address, sealed, expected_version, fence,
                                       observation_only=observation_only)
        from buldoz_store.api import Row

        return Row(row.stack, row.address, dict(data), row.row_version, row.content_version)

    # ---- journal

    def _jaad(self, entry: Mapping[str, Any]) -> list[Any]:
        return [self._store_id, entry["stack"], "journal", entry["run_id"], entry["seq"]]

    def append_journal(self, entry: dict[str, Any], fence: int) -> int:
        return self._store.append_journal(self._seal(entry["stack"], self._jaad(entry), entry, _JOURNAL_PLAIN),
                                          fence)

    def get_journal(self, run_id: str, seq: int) -> tuple[dict[str, Any], int]:
        entry, version = self._store.get_journal(run_id, seq)
        return self._open(entry["stack"], self._jaad(entry), entry), version

    def update_journal(self, run_id: str, seq: int, patch: dict[str, Any], expected_version: int, fence: int,
                       writer_run: str | None = None) -> int:
        stored, _ = self._store.get_journal(run_id, seq)
        current = self._open(stored["stack"], self._jaad(stored), stored)
        if current.get("$sealed"):
            raise EncryptionError("denied", f"journal {run_id}#{seq}: no decrypt rights")
        merged = {**current, **patch}
        sealed = self._seal(stored["stack"], self._jaad(stored), merged, _JOURNAL_PLAIN)
        out = {k: v for k, v in sealed.items() if k in patch or k == "$p"}
        return self._store.update_journal(run_id, seq, out, expected_version, fence, writer_run=writer_run)

    def open_journal(self, stack: str, subtree: str = "") -> list[dict[str, Any]]:
        return [self._open(e["stack"], self._jaad(e), e) for e in self._store.open_journal(stack, subtree)]

    # ---- runs

    def begin_run(self, run: dict[str, Any]) -> None:
        self._store.begin_run(self._seal(run["stack"], [self._store_id, run["stack"], "run", run["run_id"]], run,
                                         _RUN_PLAIN))

    def end_run(self, run_id: str, status: str, summary: dict[str, Any]) -> None:
        run = self._store.get_run(run_id)
        sealed = self._keys.encrypt_blob(run["stack"], [self._store_id, run["stack"], "run-summary", run_id],
                                         summary)
        self._store.end_run(run_id, status, {"$p": sealed})

    def _run(self, run: dict[str, Any] | None) -> dict[str, Any] | None:
        if run is None:
            return None
        out = self._open(run["stack"], [self._store_id, run["stack"], "run", run["run_id"]], run, lenient=True)
        summary = out.get("summary")
        if isinstance(summary, Mapping) and "$p" in summary:
            try:
                out["summary"] = self._keys.decrypt(
                    run["stack"], [self._store_id, run["stack"], "run-summary", run["run_id"]], summary["$p"])
            except EncryptionError:
                out["summary"] = {"$sealed": True}
        return out

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._run(self._store.get_run(run_id))  # type: ignore[return-value]

    def find_run(self, plan_hash: str) -> dict[str, Any] | None:
        return self._run(self._store.find_run(plan_hash))

    # ---- exports / readers

    def get_exports(self, stack: str) -> tuple[dict[str, Any], int | None]:
        exports, version = self._store.get_exports(stack)
        if "$p" in exports:
            exports = self._keys.decrypt(stack, [self._store_id, stack, "exports"], exports["$p"])
        elif exports:
            self._plaintext(stack, "the export set")
        return exports, version

    def put_exports(self, stack: str, exports: dict[str, Any], expected_version: int | None, fence: int) -> int:
        return self._store.put_exports(
            stack, {"$p": self._keys.encrypt_blob(stack, [self._store_id, stack, "exports"], exports)},
            expected_version, fence)

    def put_readers(self, producer: str, consumer: str, entries: list[dict[str, Any]]) -> None:
        blob = self._keys.encrypt_blob(producer, [self._store_id, producer, "readers", consumer], entries)
        self._store.put_readers(producer, consumer, [{"$p": blob}])

    def list_readers(self, producer: str) -> dict[str, list[dict[str, Any]]]:
        out = {}
        for consumer, entries in self._store.list_readers(producer).items():
            if len(entries) == 1 and "$p" in entries[0]:
                entries = self._keys.decrypt(producer, [self._store_id, producer, "readers", consumer],
                                             entries[0]["$p"])
            elif entries:
                self._plaintext(producer, f"the readers entry of {consumer}")
            out[consumer] = entries
        return out

    def close(self) -> None:
        self._store.close()
