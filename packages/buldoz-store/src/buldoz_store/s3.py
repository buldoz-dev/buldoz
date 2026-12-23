"""S3 state store: create-only generations (docs/specs/m0/04-state-store.md § S3 layout).

The only conditional primitive used is ``PUT`` with ``If-None-Match: *``.
Every logical object is a chain of immutable generations under a prefix;
writing means reading the latest generation ``n``, checking the logical
preconditions on its content, and creating ``n + 1``. A 412 means another
writer won ``n + 1``: re-read and retry, so the logical checks decide between
retrying and ``Conflict``/``LeaseLost``.

A resource shard's generation is a snapshot (the whole shard) or a delta
(the rows one write changes, on top of the latest snapshot): readers fold,
writers compact every ``snapshot_every`` deltas (04 § Delta generations).

URL: ``s3://<bucket>/<prefix>?endpoint=<url>&region=<region>``; credentials
come from the standard AWS environment/profile chain.
"""

from __future__ import annotations

import email.utils
import hashlib
import json
import random
import re
import secrets
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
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
    StoreError,
    Unavailable,
    VersionTooNew,
    check_doc_key,
    covers,
    new_dev_hmac_key,
    overlaps,
)
from .sqlite import _initial_export_version, _initial_versions, new_store_id

__all__ = ["S3Store"]

_WIDTH = 12  # zero padding of generation / seq / version numbers
_MAX_ATTEMPTS = 400
# User metadata of a generation (04 § S3 layout): the random token of the
# create that wrote it, and the token of the generation it was written on.
_TOKEN = "bdz-w"
_PREV = "bdz-p"
# GC deletes a generation only once the next one is this old (store time), and
# a write that took less than _GC_AGE_S - _GC_MARGIN_S from its LIST cannot
# have landed behind newer generations (_put_gen). The margin covers the
# whole-second resolution of Date and Last-Modified and clock skew between
# the store's front ends.
_GC_AGE_S = 10.0
_GC_MARGIN_S = 3.0
# Delta generations (04 § S3 layout, ◆ 12-22). A shard generation is either a
# snapshot, the whole document {"floors", "rows"} (layout 1, so an old shard is
# a chain of snapshots), or a delta
# {"delta": {"base", "floors", "rows"}}: the rows it changes (null: deleted),
# the floors in force (the whole map, small), and the snapshot it folds onto.
# A delta has neither "rows" nor "floors" at the top, so code that predates it
# fails on it instead of taking it for the whole shard. Readers fold the
# snapshot and the deltas after it; a writer creates a snapshot instead of a
# delta once the chain holds ``snapshot_every`` deltas or their bodies would
# pass ``snapshot_bytes``.
#
# ``meta.layout_version`` is the S3 layout, apart from ``state_version`` (the
# row schema, 03 § Migrations): 1 (or absent) = snapshots only; 2 = snapshots
# and deltas. ``open`` refuses a layout newer than S3_LAYOUT_VERSION.
S3_LAYOUT_VERSION = 2
_DELTA_LAYOUT = 2  # the first layout whose shards may hold deltas
_SNAPSHOT_EVERY = 8
_SNAPSHOT_BYTES = 256 * 1024


def _check_layout(meta: dict[str, Any]) -> None:
    """Refuse a store whose S3 layout this code does not know (it could not
    read the shard chains right)."""
    layout = int(meta.get("layout_version", 1))
    if layout > S3_LAYOUT_VERSION:
        raise VersionTooNew(
            f"S3 store layout_version {layout} > supported {S3_LAYOUT_VERSION} (04 § S3 layout); upgrade Buldoz"
        )


class _Exists(Exception):
    """Another writer created that generation first (HTTP 412 / 409)."""


class _Missing(Exception):
    """GET of a generation that was garbage-collected meanwhile."""


class _Broken(Exception):
    """A fold whose generations do not link up (one was collected and
    re-created behind meanwhile, or the cached state is not an ancestor):
    read again from a fresh LIST."""


@dataclass(frozen=True)
class _Shard:
    """A shard folded up to generation ``gen`` (key ``key``, writer token
    ``token``), whose latest snapshot is ``base``. Never changed once built
    (a reader may hold it while a writer builds the next one). ``rows``:
    address → (row_version, content_version, canonical bytes of the row
    ``{"content_version", "data", "row_version"}``); bytes, not objects:
    readers decode their own copy, and the kept state costs the garbage
    collector nothing. ``delta_bytes``: the size of the delta bodies after
    ``base``."""

    gen: int = 0
    key: str = ""
    token: str = ""
    base: int = 0
    floors: dict[str, int] = field(default_factory=dict)
    rows: dict[str, tuple[int, int, bytes]] = field(default_factory=dict)
    delta_bytes: int = 0

    @property
    def deltas(self) -> int:
        return self.gen - self.base


def _row_entry(row: dict[str, Any]) -> tuple[int, int, bytes]:
    """A row this process writes: its canonical bytes (the delta needs them)."""
    return row["row_version"], row["content_version"], canonicalize(row)


@dataclass(frozen=True)
class _Gen:
    """One shard generation as read: ``base`` None for a snapshot; ``rows``:
    address → (row_version, content_version, the row's bytes) or None (a
    delta's deletion)."""

    base: int | None
    floors: dict[str, int]
    rows: dict[str, tuple[int, int, bytes] | None]


_DECODER = json.JSONDecoder()
_WS = re.compile(r"[ \t\n\r]*")


def _members(text: str, i: int, member: Callable[[str, int], int]) -> int:
    """Walk the JSON object at ``text[i]``: ``member(name, j)`` reads the
    value that starts at ``j`` and returns where it ends. Returns the index
    after the object."""
    i = _WS.match(text, i).end()
    if text[i:i + 1] != "{":
        raise ValueError(f"object expected at {i}")
    i = _WS.match(text, i + 1).end()
    if text[i:i + 1] == "}":
        return i + 1
    while True:
        name, i = _DECODER.raw_decode(text, i)
        i = _WS.match(text, i).end()
        if not isinstance(name, str) or text[i:i + 1] != ":":
            raise ValueError(f"member expected at {i}")
        i = _WS.match(text, member(name, _WS.match(text, i + 1).end())).end()
        if text[i:i + 1] == "}":
            return i + 1
        if text[i:i + 1] != ",":
            raise ValueError(f"',' expected at {i}")
        i = _WS.match(text, i + 1).end()


def _parse_gen(body: bytes) -> _Gen:
    """A shard generation, each row kept as its own bytes: the exact text of
    its value in the body (canonical, as every generation is written so), so
    a cold read neither re-encodes rows nor keeps parsed objects, and a
    snapshot made later reuses them as they are."""
    text = body.decode("utf-8")
    found: dict[str, Any] = {"base": None, "floors": {}}
    rows: dict[str, tuple[int, int, bytes] | None] = {}

    def row(address: str, j: int) -> int:
        value, end = _DECODER.raw_decode(text, j)
        rows[address] = None if value is None else (
            value["row_version"], value["content_version"], text[j:end].encode("utf-8"))
        return end

    def member(name: str, j: int) -> int:
        if name == "rows":
            return _members(text, j, row)
        if name == "delta":
            found["delta"] = True
            return _members(text, j, member)
        found[name], end = _DECODER.raw_decode(text, j)
        return end

    _members(text, 0, member)
    if found.get("delta") and not isinstance(found["base"], int):
        raise ValueError("a delta names its base")
    return _Gen(found["base"] if found.get("delta") else None, dict(found["floors"]), rows)


def _jcs_object(members: dict[str, bytes]) -> bytes:
    """The JCS of an object whose member values are already canonical bytes:
    members sorted by the UTF-16 code units of their names (RFC 8785 § 3.2.3).
    A snapshot is assembled from the rows' bytes without re-encoding them."""
    ordered = sorted(members.items(), key=lambda item: item[0].encode("utf-16-be"))
    return b"{" + b",".join(canonicalize(name) + b":" + value for name, value in ordered) + b"}"


def _num(n: int) -> str:
    return f"{n:0{_WIDTH}d}"


def _date_of(response: dict[str, Any]) -> float | None:
    """The Date header of a response (store time)."""
    date = response.get("ResponseMetadata", {}).get("HTTPHeaders", {}).get("date")
    return email.utils.parsedate_to_datetime(date).timestamp() if date else None


def _gen_of(key: str) -> int:
    return int(key.rsplit("/", 1)[1][:-5])


def _clock() -> float:
    """Seconds on a clock that keeps running during suspend (04 § Time)."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic()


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
        # The last generation body (and writer token) this process wrote or
        # read, per prefix (chain). A generation is create-only, never
        # rewritten: a key the LIST names as the newest always holds the same
        # bytes (a key re-created after GC is never the newest, see _put_gen),
        # so no GET is needed then (the chain's writer is usually this process).
        self._bodies: dict[str, tuple[str, bytes, str]] = {}
        self._bodies_lock = threading.Lock()
        # Shard chains: the newest folded state this process wrote or read, per
        # prefix. Generations are immutable, so a reader whose LIST names that
        # key needs no GET, and one that finds newer deltas fetches only those.
        self._folded: dict[str, _Shard] = {}
        self._layout_version = 0  # meta.layout_version as this handle last read or wrote it
        self._dirty: set[str] = set()  # shard chains this handle wrote a delta to (compacted at release)
        self._layout_lock = threading.Lock()

    # ------------------------------------------------------------------ s3 plumbing

    def _key(self, *parts: str) -> str:
        return "/".join(p for p in (self.prefix, *parts) if p)

    def _note_date(self, response: dict[str, Any]) -> None:
        date = _date_of(response)
        if date is not None:
            self._last_date = date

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

    def _get(self, key: str) -> tuple[Any, str]:
        """(content, writer token) of one generation."""
        with self._bodies_lock:
            cached_key, body, token = self._bodies.get(key.rsplit("/", 1)[0], ("", b"", ""))
        if cached_key != key:
            response = self._call("get_object", Key=key)
            body = response["Body"].read()
            token = response.get("Metadata", {}).get(_TOKEN, "")
            self._remember(key, body, token)
        return (json.loads(body) if body else None), token

    def _create(self, key: str, value: Any) -> None:
        """Create-only marker (run index, plan index): no chain, no token."""
        self._call(
            "put_object",
            Key=key,
            Body=canonicalize(value),
            IfNoneMatch="*",
            ContentType="application/json",
        )

    def _remember(self, key: str, body: bytes, token: str) -> None:
        with self._bodies_lock:
            self._bodies[key.rsplit("/", 1)[0]] = (key, body, token)

    def _forget(self, key: str) -> None:
        with self._bodies_lock:
            chain = key.rsplit("/", 1)[0]
            if self._bodies.get(chain, ("",))[0] == key:
                del self._bodies[chain]

    # ------------------------------------------------------------------ generation chains

    def _read(self, prefix: str) -> tuple[int, Any, list[tuple[str, float]], str]:
        """(generation, content, [(key, last_modified)], writer token) of the
        newest generation; (0, None, [], "") if none."""
        for _ in range(_MAX_ATTEMPTS):
            gens = self._list_gens(prefix)
            if not gens:
                return 0, None, [], ""
            try:
                content, token = self._get(gens[-1][0])
            except _Missing:
                continue  # garbage-collected between LIST and GET: re-list
            return _gen_of(gens[-1][0]), content, gens, token
        raise Unavailable(f"could not read {prefix}")

    def _list_gens(self, prefix: str, after: str | None = None) -> list[tuple[str, float]]:
        """The generations of a chain, oldest first: (key, Last-Modified);
        only those after the key ``after`` if given."""
        out: list[tuple[str, float]] = []
        kwargs: dict[str, Any] = {"Prefix": self._key(prefix) + "/", "Delimiter": "/"}
        if after is not None:
            kwargs["StartAfter"] = after
        while True:
            page = self._call("list_objects_v2", **kwargs)
            out += [(o["Key"], o["LastModified"].timestamp()) for o in page.get("Contents", [])
                    if o["Key"].endswith(".json")]
            if not page.get("IsTruncated"):
                return sorted(out)
            kwargs["ContinuationToken"] = page["NextContinuationToken"]

    def _latest(self, prefix: str) -> tuple[int, Any, list[tuple[str, float]]]:
        """(generation, content, keys) of the newest generation; (0, None, []) if none."""
        gen, content, keys, _ = self._read(prefix)
        return gen, content, keys

    def _gen_key(self, prefix: str, gen: int) -> str:
        return self._key(prefix, _num(gen) + ".json")

    def _put_gen(self, prefix: str, gen: int, value: Any, prev_token: str, listed_at: float | None,
                 body: bytes | None = None) -> str | None:
        """Create generation ``gen`` of the chain ``prefix`` on top of the
        newest one, ``gen - 1`` (writer token ``prev_token``), which a LIST
        sent at ``listed_at`` (``_clock``) named. ``listed_at`` None: a first
        generation nothing was listed for. ``body``: ``value`` already
        canonical (shard generations).

        Its writer token: the write is in the chain. None: it lost, to another writer's
        ``gen`` (412), or because it landed behind newer generations: ``gen``
        had been created by another writer and garbage-collected meanwhile, so
        the If-None-Match create succeeded although the slot was taken
        (04 § S3 layout). A generation that landed behind is never the newest
        (GC never deletes the newest), so no reader ever sees it; it is deleted.

        Each generation carries as user metadata a random token of the create
        that wrote it and the token of the generation it was written on: a 412
        on our own retried PUT (the first attempt committed, its response was
        lost) is recognised as ours, and so is a newer generation built on ours.

        Telling "landed behind" apart (04 § S3 layout, GC): GC deletes a
        generation only once the next one is ``_GC_AGE_S`` old (store time).
        Our slot was free when we listed, so if another writer took it and it
        was collected before our PUT landed, more than ``_GC_AGE_S`` passed
        between our LIST and the end of our PUT: a faster write cannot have
        landed behind and is not checked (the usual case: no extra request).
        A slower one is checked (``_landed_behind``)."""
        key = self._gen_key(prefix, gen)
        shard = body is not None
        body = canonicalize(value) if body is None else body
        token = secrets.token_hex(12)
        sent = _clock()
        try:
            self._call("put_object", Key=key, Body=body, IfNoneMatch="*", ContentType="application/json",
                       Metadata={_TOKEN: token, _PREV: prev_token})
        except _Exists:
            if self._token_of(key, _TOKEN) != token:
                return None
            # ours: an earlier attempt of this same request committed it
        slow = listed_at is None or _clock() - listed_at >= _GC_AGE_S - _GC_MARGIN_S
        if slow and self._landed_behind(prefix, gen, token, sent):
            self._forget(key)
            try:
                self._call("delete_object", Key=key)
            except (_Missing, Unavailable):
                pass  # best effort: never read (not the newest); GC deletes it later
            return None
        if not shard:  # shard chains keep their folded state instead (_folded)
            self._remember(key, body, token)
        return token

    def _landed_behind(self, prefix: str, gen: int, token: str, sent: float) -> bool:
        """After a slow create of ``gen`` (token ``token``, PUT sent at ``sent``):
        did it land behind newer generations? (``_put_gen``) LIST ours and
        what follows it: nothing (ours is the newest); ``gen + 1`` built on
        ours (it was the newest: every ``gen + 1`` was built on the newest
        ``gen``) or on another one (behind); ``gen + 1`` collected: behind,
        unless enough time passed since ours was written for ``gen + 1`` to
        be built on it and collected (``Unavailable``: outcome unknown)."""
        key = self._gen_key(prefix, gen)
        page = self._call("list_objects_v2", Prefix=self._key(prefix) + "/",
                          StartAfter=self._gen_key(prefix, gen - 1), MaxKeys=2)
        listed_at = _date_of(page) or float("inf")  # store time of the LIST
        items = [(o["Key"], o["LastModified"].timestamp()) for o in page.get("Contents", [])]
        ours = items[0][1] if items and items[0][0] == key else None  # its Last-Modified
        later = [k for k, _ in items if k > key]
        if not later:
            if ours is None:
                raise Unavailable(f"s3: outcome of the write of {key} is unknown (not listed)")
            return False  # the newest
        if later[0] == self._gen_key(prefix, gen + 1):
            built_on = self._token_of(later[0], _PREV)
            if built_on is not None:
                return built_on != token  # every generation gen + 1 was built on the newest gen
        # gen + 1 is gone. Had ours been the newest, gen + 1 was created after
        # it and could only be collected _GC_AGE_S after ours was written.
        if ours is not None and listed_at < ours + _GC_AGE_S - _GC_MARGIN_S:
            return True
        if ours is None and _clock() - sent < _GC_AGE_S - _GC_MARGIN_S:
            return True
        raise Unavailable(f"s3: outcome of the write of {key} is unknown (stalled after its PUT)")

    def _token_of(self, key: str, name: str) -> str | None:
        """A metadata token of a generation; None if the generation is gone."""
        try:
            return self._call("head_object", Key=key).get("Metadata", {}).get(name, "")
        except _Missing:
            return None

    def _update(self, prefix: str, mutate: Callable[[Any], Any]) -> tuple[int, Any]:
        """Optimistic loop: ``mutate(current_or_None)`` returns the next content
        (or raises a StoreError, which aborts). Returns (new generation, content).
        ``current`` is parsed afresh for each attempt: ``mutate`` may change it."""
        with self._prefix_lock(prefix):
            for attempt in range(_MAX_ATTEMPTS):
                listed_at = _clock()
                gen, current, keys, token = self._read(prefix)
                new = mutate(current)
                if not self._put_gen(prefix, gen + 1, new, token, listed_at):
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

    def _collect(self, keys: list[tuple[str, float]], newest: int, snapshot: int | None = None) -> None:
        """Delete old generations, oldest first, best effort: those more than
        ``history_generations`` behind ``newest`` whose next generation is at
        least ``_GC_AGE_S`` old (store time; ``_put_gen`` relies on it), and,
        in a shard chain, older than ``snapshot``, the snapshot ``newest``
        folds onto (every later generation folds onto it or a newer one).
        Stops at the first one kept or not deleted. A shard chain, collected
        once per snapshot, deletes its run of old generations in one
        DeleteObjects call (a key it fails to delete stays: a hole below the
        snapshot is harmless, each deleted key passed the age rule)."""
        keep = int(self._settings.get("history_generations", 16))
        horizon = self._last_date - _GC_AGE_S
        limit = newest - keep if snapshot is None else min(newest - keep, snapshot - 1)
        # the last listed one is followed by the generation just written
        following = [modified for _, modified in keys[1:]] + [float("inf")]
        doomed: list[str] = []
        for (key, _), next_modified in zip(keys, following, strict=False):
            if _gen_of(key) > limit or next_modified > horizon:
                break
            doomed.append(key)
        if snapshot is not None and len(doomed) > 1:
            for i in range(0, len(doomed), 1000):  # at most 1,000 keys a call
                try:
                    self._call("delete_objects", Delete={"Objects": [{"Key": k} for k in doomed[i:i + 1000]],
                                                         "Quiet": True})
                except (_Missing, Unavailable):
                    return
            return
        for key in doomed:
            try:
                self._call("delete_object", Key=key)
            except (_Missing, Unavailable):
                return

    # ------------------------------------------------------------------ lifecycle

    @staticmethod
    def permission_requirements(url: str) -> list[dict[str, Any]]:
        """What the store's own calls need (18 § Engine requirements, M7.1), in
        the neutral model: ``state_read`` (LIST of the prefix — ``s3:ListBucket``
        on the bucket, narrowed by ``s3:prefix`` —, GET and HEAD of its
        objects) and ``state_write`` (conditional PUT of new generations,
        DELETE of old ones and of a write that landed behind). Bucket-level
        reads of ``bdz state init`` (``GetEncryptionConfiguration``) are not
        a run's. Computed from the URL alone: no call, no credentials."""
        parsed = urlparse(url)
        if parsed.scheme != "s3" or not parsed.netloc:
            raise ValueError(f"not an s3 url: {url!r}")
        region = parse_qs(parsed.query).get("region", [""])[0]
        partition = "aws-cn" if region.startswith("cn-") else "aws-us-gov" if region.startswith("us-gov-") else "aws"
        bucket, prefix = parsed.netloc, parsed.path.strip("/")
        bucket_arn = f"arn:{partition}:s3:::{bucket}"
        objects = {"pattern": f"{bucket_arn}/{prefix}/*" if prefix else f"{bucket_arn}/*"}
        listing = [{"kind": "native", "key": "s3:prefix", "operator": "StringLike", "values": [f"{prefix}/*"]}
                   ] if prefix else []

        def req(phase: str, action: str, resource: dict[str, Any], conditions: list[dict[str, Any]],
                label: str, note: str) -> dict[str, Any]:
            return {"phase": phase, "backend": "store", "kind": "aws", "action": action, "resource": resource,
                    "conditions": conditions, "certainty": "always", "contingent": False, "labels": [label],
                    "source": "engine", "why": [{"operation": phase, "note": note}]}

        return [
            req("state_read", "s3:ListBucket", {"exact": bucket_arn}, listing, "list",
                "LIST of the store's generations (04 § S3 layout)"),
            req("state_read", "s3:GetObject", objects, [], "read", "GET and HEAD of the store's objects"),
            req("state_write", "s3:PutObject", objects, [], "write", "PUT If-None-Match of a new generation"),
            req("state_write", "s3:DeleteObject", objects, [], "write",
                "old generations (GC, also through DeleteObjects) and a write that landed behind"),
        ]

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
            "layout_version": S3_LAYOUT_VERSION,
            "created_at": store.now(),
            "hmac_keys": [],
            "dev_hmac_key": new_dev_hmac_key(),
            "encryption": options.get("encryption", {"mode": "fields", "keys": []}),
            "settings": {"tombstone_retention_days": 30, "shards": 16, "history_generations": 16,
                         "snapshot_every": _SNAPSHOT_EVERY, "snapshot_bytes": _SNAPSHOT_BYTES,
                         **options.get("settings", {})},
        }
        if not store._put_gen("meta", 1, meta, "", None):
            raise Conflict(f"store {url} is already initialized")
        store._settings = meta["settings"]
        store._layout_version = S3_LAYOUT_VERSION
        return store

    @classmethod
    def open(cls, url: str, *, auto_init: bool = False, test_mode: bool = False, **kw: Any) -> S3Store:
        store = cls(url, **kw)
        gen, meta, _ = store._latest("meta")
        if meta is None:
            if not auto_init:
                raise NotFound(f"no initialized store at {url} (run `bdz state init`)")
            try:
                return cls.init(url, test_mode=test_mode, **kw)
            except Conflict:  # another process initialized it meanwhile: open it
                gen, meta, _ = store._latest("meta")
        if meta.get("state_version", 0) > SUPPORTED_STATE_VERSION:
            raise VersionTooNew(
                f"store state_version {meta['state_version']} > supported {SUPPORTED_STATE_VERSION}; upgrade Buldoz"
            )
        _check_layout(meta)
        store._settings = meta.get("settings", {})
        store._layout_version = int(meta.get("layout_version", 1))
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
        listed_at = _clock()
        gen, _, keys, token = self._read("meta")
        if gen != expected_version:
            raise Conflict("meta changed", current_version=gen)
        if not self._put_gen("meta", gen + 1, meta, token, listed_at):
            raise Conflict("meta changed", current_version=self._latest("meta")[0])
        self._collect(keys, gen + 1)
        self._settings = meta.get("settings", self._settings)
        self._layout_version = int(meta.get("layout_version", 1))
        return gen + 1

    def _ensure_delta_layout(self) -> None:
        """Before the first delta this handle writes: ``meta.layout_version``
        at least 2, so that an engine that cannot fold deltas refuses the store
        at ``open`` (04 § Delta generations, migration; lazy: a store of layout
        1 keeps its snapshots, which read as they are, and is raised by its
        first delta). ``state_version`` is the row schema's, untouched."""
        if self._layout_version >= _DELTA_LAYOUT:
            return
        with self._layout_lock:
            for _ in range(_MAX_ATTEMPTS):
                meta, version = self.meta()
                _check_layout(meta)
                current = int(meta.get("layout_version", 1))
                if current >= _DELTA_LAYOUT:
                    self._layout_version = current
                    return
                try:
                    self.put_meta({**meta, "layout_version": _DELTA_LAYOUT}, version)
                    return
                except Conflict:
                    continue
        raise Unavailable("could not raise meta.layout_version for delta generations")

    def list_stacks(self) -> list[str]:
        _, prefixes = self._list("stacks", delimiter="/")
        return sorted(p.rstrip("/").rsplit("/", 1)[1] for p in prefixes)

    # ------------------------------------------------------------------ resources

    def _shard_prefix(self, stack: str, address: str) -> str:
        return f"stacks/{stack}/shards/{_shard_of(address, self._shards):02d}"

    def _shards_of(self, stack: str) -> list[_Shard]:
        prefixes = [f"stacks/{stack}/shards/{i:02d}" for i in range(self._shards)]
        with ThreadPoolExecutor(max_workers=min(16, len(prefixes))) as pool:
            return list(pool.map(self._read_shard, prefixes))

    # Shard chains: snapshots and deltas (04 § S3 layout, _DELTA_LAYOUT).

    def _read_shard(self, prefix: str) -> _Shard:
        """The shard folded up to its newest generation; an empty shard if the
        chain has none. With a folded state from earlier, only the keys after
        it are listed (a short LIST: none if nothing was written since); every
        generation number the chain ever had is at most the newest, and GC
        never deletes the newest, so an empty answer means it is still the
        newest."""
        full = False
        for _ in range(_MAX_ATTEMPTS):
            with self._bodies_lock:
                cached = self._folded.get(prefix)
            tail = cached is not None and not full
            gens = self._list_gens(prefix, after=cached.key if tail else None)
            if not gens:
                return cached if tail else _Shard()
            if cached is not None and cached.key == gens[-1][0]:
                return cached
            try:
                state = self._fold(gens, cached)
            except _Missing:
                full = True  # collected between LIST and GET, or a tail LIST not enough to fold: re-list all
                continue
            except _Broken:
                full = True
                with self._bodies_lock:
                    if self._folded.get(prefix) is cached:
                        self._folded.pop(prefix, None)
                continue
            self._keep(prefix, state)
            return state
        raise Unavailable(f"could not read {prefix}")

    def _keep(self, prefix: str, state: _Shard) -> None:
        with self._bodies_lock:
            known = self._folded.get(prefix)
            if known is None or known.gen <= state.gen:
                self._folded[prefix] = state

    def _fetch(self, key: str) -> tuple[_Gen, str, str, int]:
        """(the generation, its writer token, the token of the generation it
        was written on, its size) of one shard generation."""
        response = self._call("get_object", Key=key)
        body = response["Body"].read()
        metadata = response.get("Metadata", {})
        try:
            gen = _parse_gen(body)
        except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
            raise Unavailable(f"s3: {key} is not a shard generation: {exc}") from None
        return gen, metadata.get(_TOKEN, ""), metadata.get(_PREV, ""), len(body)

    def _fold(self, gens: list[tuple[str, float]], cached: _Shard | None) -> _Shard:
        """The shard at the newest of ``gens``: that generation if it is a
        snapshot, else its base snapshot and every delta after it, starting
        from ``cached`` when it is one of them (only newer deltas are fetched).
        Every generation must be built on the one before it (``bdz-p`` = the
        previous ``bdz-w``) and every delta name the same base: a generation
        collected and re-created behind meanwhile would not (``_Broken``)."""
        keys = {_gen_of(k): k for k, _ in gens}
        newest = _gen_of(gens[-1][0])
        content, token, prev, size = self._fetch(keys[newest])
        if content.base is None:
            return _Shard(newest, keys[newest], token, newest, content.floors, content.rows, 0)
        base = content.base
        fetched = {newest: (content, token, prev, size)}
        if cached is not None and cached.base == base and base <= cached.gen < newest:
            state, start = cached, cached.gen + 1
        else:
            if base not in keys:
                raise _Missing()
            snap, snap_token, _, _ = self._fetch(keys[base])
            if snap.base is not None:
                raise _Broken()
            state, start = _Shard(base, keys[base], snap_token, base, snap.floors, snap.rows, 0), base + 1
        missing = [g for g in range(start, newest) if g not in keys]
        if missing:
            raise _Missing()
        todo = list(range(start, newest))
        if len(todo) > 2:
            with ThreadPoolExecutor(max_workers=min(8, len(todo))) as pool:
                fetched.update(zip(todo, pool.map(lambda g: self._fetch(keys[g]), todo), strict=True))
        else:
            fetched.update((g, self._fetch(keys[g])) for g in todo)
        rows = dict(state.rows)
        delta_bytes = state.delta_bytes
        for g in range(start, newest + 1):
            content, token, prev, size = fetched[g]
            if content.base != base or prev != state.token:
                raise _Broken()
            for address, entry in content.rows.items():
                if entry is None:
                    rows.pop(address, None)
                else:
                    rows[address] = entry
            delta_bytes += size
            state = _Shard(g, keys[g], token, base, content.floors, rows, delta_bytes)
        return state

    def _update_shard(
        self, prefix: str,
        change: Callable[[_Shard], tuple[dict[str, dict[str, Any] | None], dict[str, int]]] | None,
    ) -> _Shard:
        """Optimistic loop over a shard chain: ``change(state)`` returns (the
        rows it changes, address → row or None to delete; the floors after it)
        or raises a StoreError, which aborts. The next generation is a delta on
        top of the newest, or a snapshot when the chain is empty or the deltas
        after the latest snapshot reach ``snapshot_every`` generations or would
        pass ``snapshot_bytes``. ``change`` None: compact, a snapshot of the
        newest state as it is, unless it already is one. Returns the new state."""
        every = int(self._settings.get("snapshot_every", _SNAPSHOT_EVERY))
        limit = int(self._settings.get("snapshot_bytes", _SNAPSHOT_BYTES))
        with self._prefix_lock(prefix):
            for attempt in range(_MAX_ATTEMPTS):
                listed_at = _clock()
                state = self._read_shard(prefix)
                if change is None and not state.deltas:
                    return state
                changed, floors = change(state) if change is not None else ({}, state.floors)
                entries = {a: None if r is None else _row_entry(r) for a, r in changed.items()}
                gen = state.gen + 1
                body = b""
                if change is not None and state.gen and state.deltas < every:
                    body = _jcs_object({"delta": _jcs_object({
                        "base": str(state.base).encode(),
                        "floors": canonicalize(floors),
                        "rows": _jcs_object({a: b"null" if e is None else e[2] for a, e in entries.items()}),
                    })})
                    if state.delta_bytes + len(body) > limit:
                        body = b""
                rows = dict(state.rows)
                for address, entry in entries.items():
                    if entry is None:
                        rows.pop(address, None)
                    else:
                        rows[address] = entry
                if body:
                    self._ensure_delta_layout()
                    with self._bodies_lock:
                        self._dirty.add(prefix)
                    new = _Shard(gen, self._gen_key(prefix, gen), "", state.base, floors, rows,
                                 state.delta_bytes + len(body))
                else:
                    body = _jcs_object({"floors": canonicalize(floors),
                                        "rows": _jcs_object({a: e[2] for a, e in rows.items()})})
                    new = _Shard(gen, self._gen_key(prefix, gen), "", gen, floors, rows, 0)
                token = self._put_gen(prefix, gen, None, state.token, listed_at, body=body)
                if token is None:
                    time.sleep(random.uniform(0, min(0.002 * (attempt + 1), 0.05)))
                    continue
                new = _Shard(new.gen, new.key, token, new.base, new.floors, new.rows, new.delta_bytes)
                self._keep(prefix, new)
                if new.base == gen:
                    # GC after a snapshot only (every snapshot_every writes),
                    # from a full LIST: the reads in between list only the tail
                    self._collect(self._list_gens(prefix), gen, snapshot=gen)
                return new
        raise Unavailable(f"too much contention on {prefix}")

    def list_resources(self, stack: str, subtree: str = "", include_gone: bool = False) -> list[Row]:
        rows = []
        for shard in self._shards_of(stack):
            for address, (rv, cv, raw) in shard.rows.items():
                if not covers(subtree, address):
                    continue
                data = json.loads(raw)["data"]
                if include_gone or data.get("status") != "gone":
                    rows.append(Row(stack, address, data, rv, cv))
        return sorted(rows, key=lambda r: r.address)

    def get_resource(self, stack: str, address: str) -> Row:
        entry = self._read_shard(self._shard_prefix(stack, address)).rows.get(address)
        if entry is None:
            raise NotFound(f"no row {stack}/{address}")
        return Row(stack, address, json.loads(entry[2])["data"], entry[0], entry[1])

    @staticmethod
    def _check_fence(floors: dict[str, int], stack: str, address: str, fence: int) -> None:
        for subtree, floor in floors.items():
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

        def change(shard: _Shard) -> tuple[dict[str, dict[str, Any] | None], dict[str, int]]:
            self._check_fence(shard.floors, stack, address, fence)
            current = shard.rows.get(address)
            if expected_version is None:
                if current is not None:
                    raise Conflict(f"row {stack}/{address} exists", current_version=current[0])
                rv, cv = initial
            else:
                if current is None or current[0] != expected_version:
                    raise Conflict(
                        f"row {stack}/{address} is not at version {expected_version}",
                        current_version=current[0] if current else None,
                    )
                rv = current[0] + 1
                cv = current[1] if observation_only else current[1] + 1
            result.update(rv=rv, cv=cv)
            return {address: {"data": data, "row_version": rv, "content_version": cv}}, shard.floors

        self._update_shard(self._shard_prefix(stack, address), change)
        return Row(stack, address, data, result["rv"], result["cv"])

    def delete_resource(self, stack: str, address: str, expected_version: int, fence: int) -> None:
        def change(shard: _Shard) -> tuple[dict[str, dict[str, Any] | None], dict[str, int]]:
            self._check_fence(shard.floors, stack, address, fence)
            current = shard.rows.get(address)
            if current is None or current[0] != expected_version:
                raise Conflict(
                    f"row {stack}/{address} is not at version {expected_version}",
                    current_version=current[0] if current else None,
                )
            return {address: None}, shard.floors

        self._update_shard(self._shard_prefix(stack, address), change)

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
                if run.get("status") != "finished":  # a failed run may leave entries open on purpose (03)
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
        # only this run creates its first generation: none can have been collected
        if not self._put_gen(self._run_prefix(run["run_id"]), 1, run, "", _clock()):
            raise Conflict(f"run {run['run_id']} exists")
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
        # the index first: a crash between the two must not leave an entry
        # open_journal cannot find (a move's entry in the other stack)
        self._index_run(entry["stack"], entry["run_id"])
        # only this run creates its entries: none can have been collected
        if not self._put_gen(self._entry_prefix(entry["run_id"], entry["seq"]), 1, entry, "", _clock()):
            raise Conflict(f"journal entry {entry['run_id']}#{entry['seq']} exists")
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
        listed_at = _clock()
        version, entry, keys, token = self._read(prefix)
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
        if not self._put_gen(prefix, version + 1, entry, token, listed_at):
            raise Conflict(f"journal entry {run_id}#{seq} changed", current_version=self._latest(prefix)[0])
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
            if run.get("status") == "finished":
                continue  # a `failed` run may leave entries open for recover (04 § S3 layout)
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
            taken = [x for x in expired if overlaps(x.subtree, subtree)]
            outcome["taken_over"] = [x.holder["run_id"] for x in taken if x.holder.get("run_id")]
            # an expired lease not taken over stays (its holder may still renew
            # it) until an overlapping acquisition takes it over
            kept = [*alive, *(x for x in expired if not overlaps(x.subtree, subtree))]
            return {"fence_counter": counter, "leases": [x.to_wire() for x in (*kept, lease)]}

        self._update(f"stacks/{stack}/leases", mutate)
        lease: Lease = outcome["lease"]
        for run_id in outcome["taken_over"]:
            self._interrupt(run_id)
        if mode == "exclusive":
            self._raise_floors(stack, subtree, lease.fence)
        return lease

    def _raise_floors(self, stack: str, subtree: str, fence: int) -> None:
        def raise_one(i: int) -> None:
            def change(shard: _Shard) -> tuple[dict[str, dict[str, Any] | None], dict[str, int]]:
                return {}, {**shard.floors, subtree: max(shard.floors.get(subtree, 0), fence)}

            self._update_shard(f"stacks/{stack}/shards/{i:02d}", change)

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
        self._compact(lease.stack)

    def _compact(self, stack: str) -> None:
        """Best effort, when a writer is done (``release``): a snapshot on top
        of each shard of ``stack`` this handle left deltas in, so the next
        process to read it (a plan, usually) needs one GET, not K + 1. Changes
        no row: no fence, harmless whoever does it (04 § Delta generations)."""
        mine = f"stacks/{stack}/shards/"
        with self._bodies_lock:
            prefixes = sorted(p for p in self._dirty if p.startswith(mine))
            self._dirty.difference_update(prefixes)
        if not prefixes:
            return

        def compact(prefix: str) -> None:
            try:
                self._update_shard(prefix, None)
            except StoreError:
                pass  # an optimisation: the next writer compacts anyway

        with ThreadPoolExecutor(max_workers=min(16, len(prefixes))) as pool:
            list(pool.map(compact, prefixes))

    # ------------------------------------------------------------------ exports / readers

    def get_exports(self, stack: str) -> tuple[dict[str, Any], int | None]:
        gen, exports, _ = self._latest(f"stacks/{stack}/exports")
        return (exports, gen) if exports is not None else ({}, None)

    def put_exports(
        self, stack: str, exports: dict[str, Any], expected_version: int | None, fence: int,
        version: int | None = None,
    ) -> int:
        _initial_export_version(expected_version, version)
        top = max((f for shard in self._shards_of(stack) for f in shard.floors.values()), default=None)
        if top is not None and top > fence:
            raise LeaseLost(f"a newer lease (fence {top}) exists in stack {stack}")
        prefix = f"stacks/{stack}/exports"
        listed_at = _clock()
        gen, _, keys, token = self._read(prefix)
        if gen != (expected_version or 0):
            raise Conflict(f"exports of {stack} are at version {gen or None}", current_version=gen or None)
        new = version if version is not None else gen + 1  # a copy creates generation `version` directly
        if not self._put_gen(prefix, new, exports, token, listed_at):
            raise Conflict(f"exports of {stack} changed", current_version=self._latest(prefix)[0] or None)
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

    # ------------------------------------------------------------------ documents (◆ proposal, M6)
    # One generation chain per document under docs/<key>/; a deletion is a
    # generation holding null (a tombstone), so a writer that read an older
    # generation still loses its compare-and-set.

    def get_doc(self, key: str) -> tuple[dict[str, Any], int]:
        gen, doc, _ = self._latest(f"docs/{check_doc_key(key)}")
        if doc is None:
            raise NotFound(f"no document {key}")
        return doc, gen

    def _put_doc(self, key: str, doc: dict[str, Any] | None, expected_version: int | None) -> int:
        prefix = f"docs/{check_doc_key(key)}"
        listed_at = _clock()
        gen, current, keys, token = self._read(prefix)
        version = gen if current is not None else None
        if version != expected_version:
            raise Conflict(f"document {key} is at version {version}", current_version=version)
        if not self._put_gen(prefix, gen + 1, doc, token, listed_at):
            raise Conflict(f"document {key} changed", current_version=self._latest(prefix)[0])
        self._collect(keys, gen + 1)
        return gen + 1

    def put_doc(self, key: str, doc: dict[str, Any], expected_version: int | None) -> int:
        if not isinstance(doc, dict):
            raise ValueError("a document is a JSON object")
        return self._put_doc(key, doc, expected_version)

    def delete_doc(self, key: str, expected_version: int) -> None:
        self._put_doc(key, None, expected_version)

    def list_docs(self, prefix: str) -> list[str]:
        check_doc_key(prefix, prefix=True)
        root = self._key("docs") + "/"
        keys, _ = self._list(f"docs/{prefix}" if prefix else "docs")
        chains = sorted({k[len(root):].rsplit("/", 1)[0] for k in keys
                         if k.startswith(root) and k.endswith(".json") and "/" in k[len(root):]})
        out = []
        for chain in chains:
            try:
                self.get_doc(chain)
            except (NotFound, ValueError):
                continue
            out.append(chain)
        return out

    # ------------------------------------------------------------------ test support

    def raw_put_resource(self, stack: str, address: str, data: dict[str, Any]) -> Row:
        result: dict[str, int] = {}

        def change(shard: _Shard) -> tuple[dict[str, dict[str, Any] | None], dict[str, int]]:
            current = shard.rows.get(address)
            rv, cv = (current[0] + 1, current[1] + 1) if current else (1, 1)
            result.update(rv=rv, cv=cv)
            return {address: {"data": data, "row_version": rv, "content_version": cv}}, shard.floors

        self._update_shard(self._shard_prefix(stack, address), change)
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
