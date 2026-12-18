"""State commands around keys and secrets (13, 15; step 14).

The functions behind ``bdz state keys init|rotate|delete``, ``bdz state
rekey``, ``bdz state show --reveal`` and ``bdz state list`` (the CLI surface
itself is step 18). Each opens the store keys with this process's
credentials: ``secrets`` phase for anything that unwraps a key.
"""

from __future__ import annotations

import contextlib
import os
import socket
from collections.abc import Iterator, Mapping
from typing import Any

from .credentials import PhaseAuth
from .crypto import EncryptionError, Keys, SealedStore, enc_fields, is_enc, new_passphrase_kek, reencrypt
from .execute import new_run_id
from .migrate import MigratingStore
from .run import _clients, run_keys

__all__ = ["delete_key", "has_store_keys", "init_passphrase_keys", "keys_init", "keys_session", "rekey",
           "rotate_key", "state_list", "state_show"]


@contextlib.contextmanager
def keys_session(store: Any, *, settings: Mapping[str, Any] | None = None,
                 providers: Mapping[str, Any] | None = None,
                 backends: Mapping[str, Mapping[str, Any]] | None = None,
                 secrets: bool = True) -> Iterator[tuple[Keys | None, Any]]:
    """``(keys, view)``: the store keys (None when the store has none and no
    KEK is configured) and the engine's view of the store (sealed in ``full``
    mode, rows migrated). Providers named by a ``kms:`` KEK are started for
    the session and stopped after."""
    settings = dict(settings or {})
    enc = settings.get("encryption") or {}
    all_backends = {**dict(backends or {}), **(enc.get("backends") or {})}
    kinds = {spec["kind"] for spec in all_backends.values()}
    clients, started = _clients({k: v for k, v in (providers or {}).items() if k in kinds})
    try:
        auth = PhaseAuth(settings.get("credentials"), clients, all_backends)
        for kind, client in clients.items():
            client.refresher = lambda backend_id, phase, kind=kind: auth.refresh(kind, backend_id, phase)
        meta, _ = store.meta()
        keys = run_keys(store, meta["store_id"], settings, auth, create=True, secrets=secrets)
        view: Any = store
        if keys is not None and keys.mode == "full":
            view = SealedStore(store, keys, meta["store_id"])
        yield keys, MigratingStore(view)
    finally:
        for client in started:
            client.close()


def _require(keys: Keys | None) -> Keys:
    if keys is None:
        raise EncryptionError("no_kek", "the store has no keys and no KEK is configured (settings encryption.kek; "
                                        "from the CLI: `bdz state init --kek passphrase`)")
    return keys


def keys_init(keys: Keys | None, *, mode: str = "fields", stacks: list[str] | tuple[str, ...] = ()) -> None:
    """``bdz state keys init [--mode fields|full]``."""
    _require(keys).init(mode=mode, stacks=stacks)


def has_store_keys(meta: Mapping[str, Any]) -> bool:
    """The store has store keys (15 § Keys), or a KEK recorded for them."""
    enc = meta.get("encryption") or {}
    return bool(meta.get("hmac_keys") or enc.get("keys") or enc.get("kek"))


def init_passphrase_keys(store: Any, *, settings: Mapping[str, Any] | None = None, mode: str = "fields",
                         stacks: list[str] | tuple[str, ...] = (), passphrase: str | None = None) -> None:
    """Store keys under a fresh passphrase KEK (15 § Prototype decisions):
    ``bdz state init --kek passphrase`` on a new store or on one without
    store keys yet, and the first plan of an empty local store that must seal
    a value (◆ DX audit E2). The HMAC key and the data keys of ``stacks`` are
    created now (a plan cannot create them); creating the HMAC key drops the
    store's clear ``dev_hmac_key``."""
    from .environment import passphrase as env_passphrase

    if not (passphrase or env_passphrase()):
        raise EncryptionError("denied", "a passphrase KEK needs the passphrase: set BULDOZ_PASSPHRASE "
                                        "(or run from a terminal to type it)")
    meta, _ = store.meta()
    if has_store_keys(meta):
        raise EncryptionError("corrupt", "the store already has store keys (`bdz state keys list`)")
    open_entries = [st for st in store.list_stacks() if store.open_journal(st)]
    if open_entries:
        # the HMAC key changes: an interrupted operation is resolved under the key it was made with
        raise EncryptionError("corrupt", f"open journal entries in {', '.join(open_entries)}: run `bdz recover` "
                                         "first")
    enc = {**dict((settings or {}).get("encryption") or {}), "kek": new_passphrase_kek(), "mode": mode}
    if passphrase:
        enc["passphrase"] = passphrase
    with keys_session(store, settings={**dict(settings or {}), "encryption": enc}) as (keys, _view):
        keys_init(keys, mode=mode, stacks=stacks)  # the HMAC key's creation drops dev_hmac_key (Keys.hmac_key)


def rotate_key(keys: Keys | None, stack: str | None = None) -> str:
    """``bdz state keys rotate [--stack S]``: data key of ``stack``, else the HMAC key."""
    return _require(keys).rotate(stack)


def delete_key(keys: Keys | None, key_id: str, **kwargs: Any) -> None:
    """``bdz state keys delete KEY``: refused while the key may still be referenced (15 § Keys)."""
    _require(keys).delete(key_id, **kwargs)


def rekey(keys: Keys | None, view: Any, stack: str, *, ttl: float = 60.0) -> int:
    """``bdz state rekey --stack S``: every encrypted field under a retired key
    re-encrypted with the active one now (in ``full`` mode: every row
    re-sealed, and the export set and readers entries too; the stack's
    plaintext is refused from then on, 15 § mode: full). Takes an exclusive
    lease on the stack. Returns the rows rewritten."""
    keys = _require(keys)
    store_id = keys.store_id
    if keys.mode == "full" and keys.store.open_journal(stack):
        raise EncryptionError("corrupt", f"stack {stack!r} has open journal entries: `bdz recover` first")
    run_id = new_run_id()
    lease = view.acquire(stack, "", "exclusive", {"run_id": run_id, "host": socket.gethostname(),
                                                  "pid": os.getpid()}, ttl)
    written = 0
    try:
        full = keys.mode == "full"
        for row in view.list_resources(stack, include_gone=True):
            if row.data.get("$sealed"):
                raise EncryptionError("denied", f"{stack}/{row.address}: no decrypt rights")
            stale = [f for _, f in enc_fields(row.data) if keys.key_status(f["k"]) != "active"]
            if not stale and not full:
                continue
            data = reencrypt(keys, row.data, store_id=store_id, src=(stack, row.address), dst=(stack, row.address),
                             only_retired=True)
            view.put_resource(stack, row.address, data, row.row_version, lease.fence, observation_only=True)
            written += 1
        if full:
            exports, version = view.get_exports(stack)
            if version is not None:
                view.put_exports(stack, exports, version, lease.fence)
            for consumer, entries in view.list_readers(stack).items():
                view.put_readers(stack, consumer, entries)
            keys.resealed(stack)
    finally:
        view.release(lease)
    return written


def state_list(view: Any, stack: str) -> list[dict[str, Any]]:
    """``bdz state list``: ``{address, pid, status, type?}`` per row; without
    decrypt rights in ``full`` mode, addresses (and pid, status) only."""
    out = []
    for row in view.list_resources(stack, include_gone=True):
        item = {"address": row.address, "pid": row.data.get("pid"), "status": row.data.get("status")}
        if row.data.get("$sealed"):
            item["sealed"] = True
        else:
            item["type"] = row.data.get("type")
        out.append(item)
    return out


def state_show(keys: Keys | None, view: Any, stack: str, address: str, *, reveal: bool = False) -> dict[str, Any]:
    """``bdz state show ADDRESS [--reveal]``: the row; encrypted fields render
    ``(sensitive)``, or their plaintext with ``reveal`` (needs decrypt on the
    stack's data key: ``EncryptionError`` ``denied`` otherwise, SC-10).
    HMACs never reveal anything (the value is not stored)."""
    row = view.get_resource(stack, address)
    if row.data.get("$sealed"):
        raise EncryptionError("denied", f"{stack}/{address}: no decrypt rights for this stack")

    def render(value: Any, path: tuple) -> Any:
        if is_enc(value):
            if not reveal:
                return "(sensitive)"
            return _require(keys).decrypt(stack, [keys.store_id, stack, address, list(path)], value)
        if isinstance(value, Mapping) and value.get("$t") == "hmac":
            return "(sensitive)" + (f" ref={value['ref']}" if value.get("ref") else "")
        if isinstance(value, list):
            return [render(v, path + (i,)) for i, v in enumerate(value)]
        if isinstance(value, Mapping):
            return {k: render(v, path + (k,)) for k, v in value.items()}
        return value

    data = dict(row.data)
    for column in ("observed", "applied_inputs"):
        if isinstance(data.get(column), Mapping):
            data[column] = render(data[column], (column,))
    return {"address": address, "data": data, "row_version": row.row_version}
