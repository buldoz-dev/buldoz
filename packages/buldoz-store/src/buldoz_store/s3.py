"""S3 state store: create-only generations (docs/specs/m0/04-state-store.md § S3 layout).

The only conditional primitive used is ``PUT`` with ``If-None-Match: *``.
Every logical object is a chain of immutable generations under a prefix;
writing means reading the latest generation ``n``, checking the logical
preconditions on its content, and creating ``n + 1``. A 412 means another
writer won ``n + 1``: re-read and retry, so the logical checks decide between
retrying and ``Conflict``/``LeaseLost``.

URL: ``s3://<bucket>/<prefix>?endpoint=<url>&region=<region>``; credentials
come from the standard AWS environment/profile chain.
"""

from __future__ import annotations

import email.utils
import hashlib
import json
import random
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from buldoz_core import canonicalize

from .api import (
    JOURNAL_TERMINAL,
    JOURNAL_TRANSITIONS,
    SUPPORTED_STATE_VERSION,
    Conflict,
    IllegalTransition,
    Lease,
    LeaseLost,
    Locked,
    NotFound,
    Row,
    Unavailable,
    VersionTooNew,
    covers,
    new_dev_hmac_key,
    overlaps,
)
from .sqlite import _initial_export_version, _initial_versions, new_store_id

__all__ = ["S3Store"]

_WIDTH = 12  # zero padding of generation / seq / version numbers
_MAX_ATTEMPTS = 400


class _Exists(Exception):
    """Another writer created that generation first (HTTP 412 / 409)."""


class _Missing(Exception):
    """GET of a generation that was garbage-collected meanwhile."""


def _num(n: int) -> str:
    return f"{n:0{_WIDTH}d}"


def _shard_of(address: str, shards: int) -> int:
    return hashlib.sha256(address.encode("utf-8")).digest()[0] % shards


class S3Store:
    # Callers may share one object between threads: every write is a
    # conditional PUT (another thread is just another writer); writes to one
    # prefix from this process take turns (no 412 storm between our own threads).
    thread_safe = True

    def __init__(
        self,
        url: str,
        *,
        clock_offset: Callable[[], float] = lambda: 0.0,
        client: Any = None,
    ):
        parsed = urlparse(url)
        if parsed.scheme != "s3" or not parsed.netloc:
            raise ValueError(f"not an s3 url: {url!r}")
        query = parse_qs(parsed.query)
        self.bucket = parsed.netloc
        self.prefix = parsed.path.strip("/")
        self._clock_offset = clock_offset
        self._last_date = time.time()
        self._s3 = client or boto3.client(
            "s3",
            endpoint_url=query.get("endpoint", [None])[0],
            region_name=query.get("region", ["us-east-1"])[0],
            config=Config(
                s3={"addressing_style": "path"},
                retries={"max_attempts": 4, "mode": "standard"},
                max_pool_connections=32,
            ),
        )
        self._settings: dict[str, Any] = {}
        self._prefix_locks: dict[str, threading.Lock] = {}
        self._prefix_locks_guard = threading.Lock()
        self._indexed: set[tuple[str, str]] = set()  # run-index markers this process wrote or found
        # The last generation body this process wrote or read, per prefix
        # (chain). A generation is create-only, never rewritten: a key always
        # holds the same bytes, so when the LIST names that key as the latest,
        # no GET is needed (the chain's writer is usually this process).
        self._bodies: dict[str, tuple[str, bytes]] = {}
        self._bodies_lock = threading.Lock()

    # ------------------------------------------------------------------ s3 plumbing

    def _key(self, *parts: str) -> str:
        return "/".join(p for p in (self.prefix, *parts) if p)

    def _note_date(self, response: dict[str, Any]) -> None:
        date = response.get("ResponseMetadata", {}).get("HTTPHeaders", {}).get("date")
        if date:
            self._last_date = email.utils.parsedate_to_datetime(date).timestamp()

    def now(self) -> float:
        """Store time: the Date header of the store's latest response (04 § Time)."""
        return self._last_date + self._clock_offset()

    def _call(self, method: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = getattr(self._s3, method)(Bucket=self.bucket, **kwargs)
        except ClientError as exc:
            self._note_date(exc.response)
            code = exc.response.get("Error", {}).get("Code", "")
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in ("PreconditionFailed", "ConditionalRequestConflict") or status in (409, 412):
                raise _Exists() from None
            if code in ("NoSuchKey", "404") or status == 404:
                raise _Missing() from None
            raise Unavailable(f"s3 {method}: {code or status}: {exc}") from exc
        except BotoCoreError as exc:
            raise Unavailable(f"s3 {method}: {exc}") from exc
        self._note_date(response)
        return response

    def _list(self, prefix: str, delimiter: str | None = None) -> tuple[list[str], list[str]]:
        """Keys and common prefixes under ``prefix`` (relative to the store prefix)."""
        keys: list[str] = []
        prefixes: list[str] = []
        kwargs: dict[str, Any] = {"Prefix": self._key(prefix) + "/"}
        if delimiter:
            kwargs["Delimiter"] = delimiter
        while True:
            page = self._call("list_objects_v2", **kwargs)
            keys += [o["Key"] for o in page.get("Contents", [])]
            prefixes += [p["Prefix"] for p in page.get("CommonPrefixes", [])]
            if not page.get("IsTruncated"):
                return keys, prefixes
            kwargs["ContinuationToken"] = page["NextContinuationToken"]

    def _get(self, key: str) -> Any:
        with self._bodies_lock:
            cached_key, body = self._bodies.get(key.rsplit("/", 1)[0], ("", b""))
        if cached_key != key:
            body = self._call("get_object", Key=key)["Body"].read()
            self._remember(key, body)
        return json.loads(body) if body else None

    def _create(self, key: str, value: Any) -> None:
        body = canonicalize(value)
        self._call(
            "put_object",
            Key=key,
            Body=body,
            IfNoneMatch="*",
            ContentType="application/json",
        )
        self._remember(key, body)

    def _remember(self, key: str, body: bytes) -> None:
        with self._bodies_lock:
            self._bodies[key.rsplit("/", 1)[0]] = (key, body)

    # ------------------------------------------------------------------ generation chains

    def _latest(self, prefix: str) -> tuple[int, Any, list[str]]:
        """(generation, content, keys) of the newest generation; (0, None, []) if none."""
        for _ in range(_MAX_ATTEMPTS):
            keys, _ = self._list(prefix, delimiter="/")
            gens = sorted(k for k in keys if k.endswith(".json"))
            if not gens:
                return 0, None, []
            try:
                return int(gens[-1].rsplit("/", 1)[1][:-5]), self._get(gens[-1]), gens
            except _Missing:
                continue  # garbage-collected between LIST and GET: re-list
        raise Unavailable(f"could not read {prefix}")

    def _gen_key(self, prefix: str, gen: int) -> str:
        return self._key(prefix, _num(gen) + ".json")

    def _update(self, prefix: str, mutate: Callable[[Any], Any]) -> tuple[int, Any]:
        """Optimistic loop: ``mutate(current_or_None)`` returns the next content
        (or raises a StoreError, which aborts). Returns (new generation, content).
        ``current`` is parsed afresh for each attempt: ``mutate`` may change it."""
        with self._prefix_lock(prefix):
            for attempt in range(_MAX_ATTEMPTS):
                gen, current, keys = self._latest(prefix)
                new = mutate(current)
                try:
                    self._create(self._gen_key(prefix, gen + 1), new)
                except _Exists:
                    time.sleep(random.uniform(0, min(0.002 * (attempt + 1), 0.05)))
                    continue
                self._collect(keys, gen + 1)
                return gen + 1, new
        raise Unavailable(f"too much contention on {prefix}")

    def _prefix_lock(self, prefix: str) -> threading.Lock:
        with self._prefix_locks_guard:
            lock = self._prefix_locks.get(prefix)
            if lock is None:
                lock = self._prefix_locks[prefix] = threading.Lock()
            return lock

    def _collect(self, keys: list[str], newest: int) -> None:
        keep = int(self._settings.get("history_generations", 16))
        for key in keys:
            if int(key.rsplit("/", 1)[1][:-5]) <= newest - keep:
                try:
                    self._call("delete_object", Key=key)
                except (_Missing, Unavailable):
                    pass  # best effort

    # ------------------------------------------------------------------ lifecycle

    @classmethod
    def init(cls, url: str, options: dict[str, Any] | None = None, *, test_mode: bool = False, **kw: Any) -> S3Store:
        options = options or {}
        store = cls(url, **kw)
        if options.get("require_bucket_encryption", not test_mode):
            try:
                store._call("get_bucket_encryption")
            except (Unavailable, _Missing) as exc:
                raise ValueError(
                    f"bucket {store.bucket} has no default encryption (04 § S3 layout): {exc}"
                ) from None
        meta = {
            "store_id": options.get("store_id") or new_store_id(),
            "state_version": SUPPORTED_STATE_VERSION,
            "created_at": store.now(),
            "hmac_keys": [],
            "dev_hmac_key": new_dev_hmac_key(),
            "encryption": options.get("encryption", {"mode": "fields", "keys": []}),
            "settings": {"tombstone_retention_days": 30, "shards": 16, "history_generations": 16,
                         **options.get("settings", {})},
        }
        try:
            store._create(store._gen_key("meta", 1), meta)
        except _Exists:
            raise Conflict(f"store {url} is already initialized") from None
        store._settings = meta["settings"]
        return store

    @classmethod
    def open(cls, url: str, *, auto_init: bool = False, test_mode: bool = False, **kw: Any) -> S3Store:
        store = cls(url, **kw)
        gen, meta, _ = store._latest("meta")
        if meta is None:
            if not auto_init:
                raise NotFound(f"no initialized store at {url} (run `bdz state init`)")
            return cls.init(url, test_mode=test_mode, **kw)
        if meta.get("state_version", 0) > SUPPORTED_STATE_VERSION:
            raise VersionTooNew(
                f"store state_version {meta['state_version']} > supported {SUPPORTED_STATE_VERSION}; upgrade Buldoz"
            )
        store._settings = meta.get("settings", {})
        return store

    def close(self) -> None:
        pass

    @property
    def _shards(self) -> int:
        return int(self._settings.get("shards", 16))

    # ------------------------------------------------------------------ meta

    def meta(self) -> tuple[dict[str, Any], int]:
        gen, meta, _ = self._latest("meta")
        if meta is None:
            raise NotFound("store has no meta")
        return meta, gen

    def put_meta(self, meta: dict[str, Any], expected_version: int) -> int:
        gen, _, keys = self._latest("meta")
        if gen != expected_version:
            raise Conflict("meta changed", current_version=gen)
        try:
            self._create(self._gen_key("meta", gen + 1), meta)
        except _Exists:
            raise Conflict("meta changed", current_version=gen + 1) from None
        self._collect(keys, gen + 1)
        self._settings = meta.get("settings", self._settings)
        return gen + 1

    def list_stacks(self) -> list[str]:
        _, prefixes = self._list("stacks", delimiter="/")
        return sorted(p.rstrip("/").rsplit("/", 1)[1] for p in prefixes)

    # ------------------------------------------------------------------ resources

    def _shard_prefix(self, stack: str, address: str) -> str:
        return f"stacks/{stack}/shards/{_shard_of(address, self._shards):02d}"

    def _shards_of(self, stack: str) -> list[dict[str, Any]]:
        prefixes = [f"stacks/{stack}/shards/{i:02d}" for i in range(self._shards)]
        with ThreadPoolExecutor(max_workers=min(16, len(prefixes))) as pool:
            docs = list(pool.map(lambda p: self._latest(p)[1], prefixes))
        return [d or {"floors": {}, "rows": {}} for d in docs]

    def list_resources(self, stack: str, subtree: str = "", include_gone: bool = False) -> list[Row]:
        rows = []
        for doc in self._shards_of(stack):
            for address, r in doc["rows"].items():
                if covers(subtree, address) and (include_gone or r["data"].get("status") != "gone"):
                    rows.append(Row(stack, address, r["data"], r["row_version"], r["content_version"]))
        return sorted(rows, key=lambda r: r.address)

    def get_resource(self, stack: str, address: str) -> Row:
        _, doc, _ = self._latest(self._shard_prefix(stack, address))
        r = (doc or {}).get("rows", {}).get(address)
        if r is None:
            raise NotFound(f"no row {stack}/{address}")
        return Row(stack, address, r["data"], r["row_version"], r["content_version"])

    @staticmethod
    def _check_fence(doc: dict[str, Any], stack: str, address: str, fence: int) -> None:
        for subtree, floor in doc["floors"].items():
            if floor > fence and covers(subtree, address):
                raise LeaseLost(
                    f"a newer lease (fence {floor} on {stack}/{subtree or '*'}) covers {address}", floor=floor
                )

    def put_resource(
        self,
        stack: str,
        address: str,
        data: dict[str, Any],
        expected_version: int | None,
        fence: int,
        observation_only: bool = False,
        versions: list[int] | None = None,
    ) -> Row:
        result: dict[str, int] = {}
        initial = _initial_versions(expected_version, versions)

        def mutate(doc: Any) -> Any:
            doc = doc or {"floors": {}, "rows": {}}
            self._check_fence(doc, stack, address, fence)
            current = doc["rows"].get(address)
            if expected_version is None:
                if current is not None:
                    raise Conflict(f"row {stack}/{address} exists", current_version=current["row_version"])
                rv, cv = initial
            else:
                if current is None or current["row_version"] != expected_version:
                    raise Conflict(
                        f"row {stack}/{address} is not at version {expected_version}",
                        current_version=current["row_version"] if current else None,
                    )
                rv = current["row_version"] + 1
                cv = current["content_version"] if observation_only else current["content_version"] + 1
            doc["rows"][address] = {"data": data, "row_version": rv, "content_version": cv}
            result.update(rv=rv, cv=cv)
            return doc

        self._update(self._shard_prefix(stack, address), mutate)
        return Row(stack, address, data, result["rv"], result["cv"])

    def delete_resource(self, stack: str, address: str, expected_version: int, fence: int) -> None:
        def mutate(doc: Any) -> Any:
            doc = doc or {"floors": {}, "rows": {}}
            self._check_fence(doc, stack, address, fence)
            current = doc["rows"].get(address)
            if current is None or current["row_version"] != expected_version:
                raise Conflict(
                    f"row {stack}/{address} is not at version {expected_version}",
                    current_version=current["row_version"] if current else None,
                )
            del doc["rows"][address]
            return doc

        self._update(self._shard_prefix(stack, address), mutate)

    def _all_rows(self) -> list[Row]:
        rows = []
        for stack in self.list_stacks():
            rows += self.list_resources(stack, include_gone=True)
        return rows

    def find_by_pid(self, pid: str, include_gone: bool = False) -> list[Row]:
        return [
            r for r in self._all_rows()
            if r.data.get("pid") == pid and (include_gone or r.data.get("status") != "gone")
        ]

    def verify(self, stack: str | None = None) -> list[dict[str, Any]]:
        findings: list[dict[str, Any]] = []
        rows = self._all_rows()
        by_pid: dict[str, list[Row]] = {}
        for r in rows:
            if r.data.get("pid") and r.data.get("status") != "gone":
                by_pid.setdefault(r.data["pid"], []).append(r)
        for pid, group in by_pid.items():
            if len(group) < 2 or _is_move_pair(group):
                continue
            for r in group:
                if stack is None or r.stack == stack:
                    findings.append({"code": "duplicate_pid", "stack": r.stack, "address": r.address,
                                     "message": f"pid {pid} is claimed by {len(group)} live rows"})
        for r in rows:
            if r.data.get("status") != "moving" or (stack is not None and r.stack != stack):
                continue
            move = r.data.get("move") or {}
            try:
                entry, _ = self.get_journal(move.get("run_id", ""), int(move.get("seq", 0)))
                open_ = entry.get("status") not in JOURNAL_TERMINAL
            except NotFound:
                open_ = False
            if not open_:
                findings.append({"code": "moving_without_entry", "stack": r.stack, "address": r.address,
                                 "message": "row is moving but its move journal entry is missing or closed"})
        for s in [stack] if stack else self.list_stacks():
            for run in self._runs_of(s):
                if run.get("status") not in ("finished", "failed"):
                    continue
                for entry in self._entries_of(run["run_id"]):
                    if entry.get("status") not in JOURNAL_TERMINAL and entry.get("stack") == s:
                        findings.append({
                            "code": "open_entry_of_finished_run", "stack": s, "address": entry.get("address"),
                            "message": f"journal entry {run['run_id']}#{entry['seq']} is open but its run ended",
                        })
        return findings

    # ------------------------------------------------------------------ runs

    def _run_prefix(self, run_id: str) -> str:
        return f"runs/{run_id}"

    def _index_run(self, stack: str, run_id: str) -> None:
        """The (create-only, never rewritten) index marker of a run: once per
        process, not at every journal append."""
        if (stack, run_id) in self._indexed:
            return
        try:
            self._create(self._key("stacks", stack, "run-index", run_id), {})
        except _Exists:
            pass
        self._indexed.add((stack, run_id))

    def begin_run(self, run: dict[str, Any]) -> None:
        run = {"status": "running", **run}
        try:
            self._create(self._gen_key(self._run_prefix(run["run_id"]), 1), run)
        except _Exists:
            raise Conflict(f"run {run['run_id']} exists") from None
        self._index_run(run["stack"], run["run_id"])
        if run.get("plan_hash"):
            try:
                self._create(self._key("plans", run["plan_hash"].replace(":", "_"), run["run_id"]), {})
            except _Exists:
                pass

    def get_run(self, run_id: str) -> dict[str, Any]:
        _, run, _ = self._latest(self._run_prefix(run_id))
        if run is None:
            raise NotFound(f"no run {run_id}")
        return run

    def end_run(self, run_id: str, status: str, summary: dict[str, Any]) -> None:
        def mutate(run: Any) -> Any:
            if run is None:
                raise NotFound(f"no run {run_id}")
            run.update(status=status, summary=summary, finished_at=self.now())
            return run

        self._update(self._run_prefix(run_id), mutate)

    def _interrupt(self, run_id: str) -> None:
        def mutate(run: Any) -> Any:
            if run is None:
                raise NotFound(run_id)
            if run.get("status") == "running":
                run["status"] = "interrupted"
            return run

        try:
            self._update(self._run_prefix(run_id), mutate)
        except NotFound:
            pass

    def find_run(self, plan_hash: str) -> dict[str, Any] | None:
        keys, _ = self._list(f"plans/{plan_hash.replace(':', '_')}")
        if not keys:
            return None
        return self.get_run(sorted(keys)[-1].rsplit("/", 1)[1])

    def _runs_of(self, stack: str) -> list[dict[str, Any]]:
        keys, _ = self._list(f"stacks/{stack}/run-index")
        return [self.get_run(k.rsplit("/", 1)[1]) for k in sorted(keys)]

    def _check_run_alive(self, run_id: str) -> None:
        status = self.get_run(run_id).get("status")
        if status == "interrupted":
            raise LeaseLost(f"run {run_id} was interrupted by a lease takeover")

    # ------------------------------------------------------------------ journal

    def _entry_prefix(self, run_id: str, seq: int) -> str:
        return f"journal/{run_id}/{_num(seq)}"

    def append_journal(self, entry: dict[str, Any], fence: int) -> int:
        for key in ("run_id", "seq", "stack", "address"):
            if key not in entry:
                raise ValueError(f"journal entry needs {key!r}")
        entry.setdefault("status", "intent")
        self._check_run_alive(entry["run_id"])
        try:
            self._create(self._gen_key(self._entry_prefix(entry["run_id"], entry["seq"]), 1), entry)
        except _Exists:
            raise Conflict(f"journal entry {entry['run_id']}#{entry['seq']} exists") from None
        self._index_run(entry["stack"], entry["run_id"])
        return 1

    def get_journal(self, run_id: str, seq: int) -> tuple[dict[str, Any], int]:
        version, entry, _ = self._latest(self._entry_prefix(run_id, seq))
        if entry is None:
            raise NotFound(f"no journal entry {run_id}#{seq}")
        return entry, version

    def update_journal(
        self, run_id: str, seq: int, patch: dict[str, Any], expected_version: int, fence: int,
        writer_run: str | None = None,
    ) -> int:
        prefix = self._entry_prefix(run_id, seq)
        version, entry, keys = self._latest(prefix)
        if entry is None:
            raise NotFound(f"no journal entry {run_id}#{seq}")
        if version != expected_version:
            raise Conflict(f"journal entry {run_id}#{seq} is at version {version}", current_version=version)
        status = entry.get("status", "intent")
        new_status = patch.get("status", status)
        if new_status not in JOURNAL_TRANSITIONS.get(status, frozenset()):
            raise IllegalTransition(f"journal entry {run_id}#{seq}: {status} -> {new_status} is not allowed")
        self._check_run_alive(writer_run or run_id)
        entry.update(patch)
        entry["status"] = new_status
        try:
            self._create(self._gen_key(prefix, version + 1), entry)
        except _Exists:
            raise Conflict(f"journal entry {run_id}#{seq} changed", current_version=version + 1) from None
        self._collect(keys, version + 1)
        return version + 1

    def _entries_of(self, run_id: str) -> list[dict[str, Any]]:
        _, prefixes = self._list(f"journal/{run_id}", delimiter="/")
        entries = []
        for p in sorted(prefixes):
            seq = int(p.rstrip("/").rsplit("/", 1)[1])
            entry, _ = self.get_journal(run_id, seq)
            entries.append(entry)
        return entries

    def open_journal(self, stack: str, subtree: str = "") -> list[dict[str, Any]]:
        out = []
        for run in self._runs_of(stack):
            if run.get("status") in ("finished", "failed"):
                continue
            for entry in self._entries_of(run["run_id"]):
                if (
                    entry.get("stack") == stack
                    and entry.get("status") not in JOURNAL_TERMINAL
                    and covers(subtree, entry["address"])
                ):
                    out.append(entry)
        return sorted(out, key=lambda e: (e["run_id"], e["seq"]))

    # ------------------------------------------------------------------ leases

    def acquire(
        self, stack: str, subtree: str, mode: str, holder: dict[str, Any], ttl_s: float = 60.0
    ) -> Lease:
        if mode not in ("exclusive", "shared"):
            raise ValueError(f"lease mode {mode!r}")
        outcome: dict[str, Any] = {}

        def mutate(record: Any) -> Any:
            record = record or {"fence_counter": 0, "leases": []}
            now = self.now()
            leases = [Lease.from_wire(x) for x in record["leases"]]
            alive = [x for x in leases if x.granted_at + x.ttl_s > now]
            expired = [x for x in leases if x.granted_at + x.ttl_s <= now]
            for x in alive:
                if overlaps(x.subtree, subtree) and "exclusive" in (mode, x.mode):
                    raise Locked(
                        f"{stack}/{x.subtree or '*'} is held by run {x.holder.get('run_id')}",
                        holder=x.holder, subtree=x.subtree, mode=x.mode,
                    )
            counter = record["fence_counter"] + 1
            lease = Lease(stack, subtree, mode, counter, dict(holder), now, float(ttl_s))
            outcome["lease"] = lease
            outcome["taken_over"] = [
                x.holder["run_id"] for x in expired if overlaps(x.subtree, subtree) and x.holder.get("run_id")
            ]
            return {"fence_counter": counter, "leases": [x.to_wire() for x in (*alive, lease)]}

        self._update(f"stacks/{stack}/leases", mutate)
        lease: Lease = outcome["lease"]
        for run_id in outcome["taken_over"]:
            self._interrupt(run_id)
        if mode == "exclusive":
            self._raise_floors(stack, subtree, lease.fence)
        return lease

    def _raise_floors(self, stack: str, subtree: str, fence: int) -> None:
        def raise_one(i: int) -> None:
            def mutate(doc: Any) -> Any:
                doc = doc or {"floors": {}, "rows": {}}
                doc["floors"][subtree] = max(doc["floors"].get(subtree, 0), fence)
                return doc

            self._update(f"stacks/{stack}/shards/{i:02d}", mutate)

        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(raise_one, range(self._shards)))

    def _edit_lease(self, lease: Lease, edit: Callable[[list[Lease], int], list[Lease]]) -> None:
        def mutate(record: Any) -> Any:
            record = record or {"fence_counter": 0, "leases": []}
            leases = [Lease.from_wire(x) for x in record["leases"]]
            matches = [i for i, x in enumerate(leases) if x.fence == lease.fence and x.subtree == lease.subtree]
            if not matches:
                raise LeaseLost(f"lease {lease.stack}/{lease.subtree or '*'} #{lease.fence} is gone")
            return {"fence_counter": record["fence_counter"],
                    "leases": [x.to_wire() for x in edit(leases, matches[0])]}

        self._update(f"stacks/{lease.stack}/leases", mutate)

    def renew(self, lease: Lease) -> Lease:
        renewed: dict[str, Lease] = {}

        def edit(leases: list[Lease], i: int) -> list[Lease]:
            x = leases[i]
            leases[i] = renewed["lease"] = Lease(x.stack, x.subtree, x.mode, x.fence, x.holder, self.now(), x.ttl_s)
            return leases

        self._edit_lease(lease, edit)
        return renewed["lease"]

    def release(self, lease: Lease) -> None:
        self._edit_lease(lease, lambda leases, i: leases[:i] + leases[i + 1:])

    # ------------------------------------------------------------------ exports / readers

    def get_exports(self, stack: str) -> tuple[dict[str, Any], int | None]:
        gen, exports, _ = self._latest(f"stacks/{stack}/exports")
        return (exports, gen) if exports is not None else ({}, None)

    def put_exports(
        self, stack: str, exports: dict[str, Any], expected_version: int | None, fence: int,
        version: int | None = None,
    ) -> int:
        _initial_export_version(expected_version, version)
        top = max((f for d in self._shards_of(stack) for f in d["floors"].values()), default=None)
        if top is not None and top > fence:
            raise LeaseLost(f"a newer lease (fence {top}) exists in stack {stack}")
        prefix = f"stacks/{stack}/exports"
        gen, _, keys = self._latest(prefix)
        if gen != (expected_version or 0):
            raise Conflict(f"exports of {stack} are at version {gen or None}", current_version=gen or None)
        new = version if version is not None else gen + 1  # a copy creates generation `version` directly
        try:
            self._create(self._gen_key(prefix, new), exports)
        except _Exists:
            raise Conflict(f"exports of {stack} changed", current_version=new) from None
        self._collect(keys, new)
        return new

    def put_readers(self, producer: str, consumer: str, entries: list[dict[str, Any]]) -> None:
        self._update(f"stacks/{producer}/readers/{consumer}", lambda _current: list(entries))

    def list_readers(self, producer: str) -> dict[str, list[dict[str, Any]]]:
        _, prefixes = self._list(f"stacks/{producer}/readers", delimiter="/")
        out = {}
        for p in sorted(prefixes):
            consumer = p.rstrip("/").rsplit("/", 1)[1]
            _, entries, _ = self._latest(f"stacks/{producer}/readers/{consumer}")
            if entries:
                out[consumer] = entries
        return out

    # ------------------------------------------------------------------ test support

    def raw_put_resource(self, stack: str, address: str, data: dict[str, Any]) -> Row:
        result: dict[str, int] = {}

        def mutate(doc: Any) -> Any:
            doc = doc or {"floors": {}, "rows": {}}
            current = doc["rows"].get(address)
            rv, cv = (current["row_version"] + 1, current["content_version"] + 1) if current else (1, 1)
            doc["rows"][address] = {"data": data, "row_version": rv, "content_version": cv}
            result.update(rv=rv, cv=cv)
            return doc

        self._update(self._shard_prefix(stack, address), mutate)
        return Row(stack, address, data, result["rv"], result["cv"])


def _is_move_pair(rows: list[Row]) -> bool:
    if len(rows) != 2:
        return False
    for a, b in (rows, rows[::-1]):
        if a.data.get("status") == "moving":
            move = a.data.get("move") or {}
            if (move.get("to_stack"), move.get("to_address")) == (b.stack, b.address):
                return True
    return False
