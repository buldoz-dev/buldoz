# store-rpc wire protocol

How the conformance suite (and any tool) drives a state store implementation
from outside (04 § Store harness). Python: `python -m buldoz_store.rpc`;
later `bdz internal store-rpc`. The suite reads the command from
`BULDOZ_STORE_RPC` (default: `<python> -m buldoz_store.rpc`).

## Process

```
<cmd> --store <url> [--test-mode]
```

- `url`: `sqlite:<path>` or `s3://<bucket>/<prefix>?endpoint=<url>&region=<r>` (credentials from the
  standard AWS environment).
- `--test-mode` enables the `_test.*` methods. Never used in production.
- The store is opened lazily by the first call other than `init`/`open`;
  opening an uninitialized store fails with `NotFound`.

## Framing

Both directions: 4-byte big-endian length, then that many bytes of UTF-8 JSON.

```
request  {"id": 1, "method": "put_resource", "params": {...}}
response {"id": 1, "result": ...}
       | {"id": 1, "error": {"code": "Conflict", "message": "...", "details": {...}}}
```

Error codes: `NotFound`, `Conflict`, `LeaseLost`, `Locked`, `IllegalTransition`,
`Unavailable`, `VersionTooNew`, `Corrupt`, `Denied`, plus `BadRequest` (unknown method,
bad params). One request at a time per process; EOF on stdin ends the process.

## Methods

Parameters are the keyword arguments of `buldoz_store.api.Store`, results
are JSON forms:

| Method | Params | Result |
|---|---|---|
| `methods` | — | list of supported method names |
| `init` | `options?: {store_id?, settings?, encryption?}` | `{store_id}` (`Conflict` if initialized) |
| `open` | `auto_init?: bool` | `{store_id}` |
| `meta` | — | `{meta, version}` |
| `put_meta` | `meta, expected_version` | `{version}` |
| `list_stacks` | — | `[stack]` |
| `list_resources` | `stack, subtree?="", include_gone?=false` | `[Row]` |
| `get_resource` | `stack, address` | `Row` |
| `put_resource` | `stack, address, data, expected_version (int\|null), fence, observation_only?=false, versions?` | `Row` |
| `delete_resource` | `stack, address, expected_version, fence` | `null` |
| `find_by_pid` | `pid, include_gone?=false` | `[Row]` |
| `verify` | `stack?` | `[{code, message, stack, address?}]` |
| `append_journal` | `entry, fence` | `{version}` |
| `get_journal` | `run_id, seq` | `{entry, version}` |
| `update_journal` | `run_id, seq, patch, expected_version, fence` | `{version}` |
| `open_journal` | `stack, subtree?=""` | `[entry]` |
| `acquire` | `stack, subtree, mode, holder, ttl_s?=60` | `Lease` |
| `renew` | `lease` | `Lease` |
| `release` | `lease` | `null` |
| `begin_run` | `run` | `null` |
| `end_run` | `run_id, status, summary` | `null` |
| `get_run` | `run_id` | `run` |
| `find_run` | `plan_hash` | `run \| null` |
| `get_exports` | `stack` | `{exports, version}` (`version` null if none) |
| `put_exports` | `stack, exports, expected_version (int\|null), fence, version?` | `{version}` |
| `put_readers` | `producer, consumer, entries` | `null` |
| `list_readers` | `producer` | `{consumer: [entry]}` |
| `get_doc` | `key` | `{doc, version}` (`NotFound` if absent) |
| `put_doc` | `key, doc, expected_version (int\|null)` | `{version}` |
| `delete_doc` | `key, expected_version` | `null` |
| `list_docs` | `prefix` | `[key]` |

**(proposal, `bdz state copy`)** `versions` = `[row_version, content_version]`
and `version` give a **created** row / export set (`expected_version` null)
those versions instead of `[1, 1]` / `1`, so a copied store keeps the versions
plans pin (08 § Preconditions); with `expected_version` set → `BadRequest`.

**◆ (proposal, M6)** Documents: small JSON objects by key (`/`-separated
segments of `[A-Za-z0-9._:-]`, e.g. `reconcile/app/status`), compare-and-set
like `meta`, unfenced; `list_docs` is segment-wise (`""` lists all). The
reconciler's records live there ([17 § State additions](../../../../docs/specs/m0/17-reconciler.md#state-additions)).

`Row` = `{stack, address, data, row_version, content_version}`;
`Lease` = `{stack, subtree, mode, fence, holder, granted_at, ttl_s}`.

Test-only (`--test-mode`):

| Method | Params | Effect |
|---|---|---|
| `_test.advance_clock` | `seconds` | moves this process's store clock forward (expiry tests without sleeping) |
| `_test.set_clock_offset` | `seconds` | absolute offset of the store clock |
| `_test.raw_put_resource` | `stack, address, data` | writes a row bypassing CAS and fences (corruption setups) |

For SQLite the store clock is the clock of the process that writes the
database; for S3 it is the `Date` header of the store's responses. Either
way the offset is per process, so every process of one test must apply the
same offset.

In test mode the S3 store skips the bucket default-encryption check at
`init` unless `options.require_bucket_encryption` is true.
