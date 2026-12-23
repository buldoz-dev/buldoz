"""S3 store, delta generations (04 § S3 layout, ◆ 12-22): a shard generation
is a snapshot or a delta on top of the latest snapshot; readers fold, writers
compact every ``snapshot_every`` deltas or ``snapshot_bytes`` bytes; GC never
breaks a fold chain; old-layout shards (snapshots only, ``layout_version`` 1)
still read, and the first delta raises ``layout_version`` to 2;
``state_version`` (the row schema) is never touched.

Runs when ``BULDOZ_TEST_S3_ENDPOINT`` points at VersityGW (see
conformance/store/conftest.py), except the pure helpers at the top."""

from __future__ import annotations

import json
import os
import random
import threading
import uuid

import pytest

from buldoz_core import canonicalize
from buldoz_store import s3
from buldoz_store.api import SUPPORTED_STATE_VERSION, Conflict, LeaseLost, NotFound, VersionTooNew
from buldoz_store.s3 import S3Store

ENDPOINT = os.environ.get("BULDOZ_TEST_S3_ENDPOINT")
BUCKET = os.environ.get("BULDOZ_TEST_S3_BUCKET", "buldoz-test")

needs_s3 = pytest.mark.skipif(not ENDPOINT, reason="BULDOZ_TEST_S3_ENDPOINT unset")
SHARD = "stacks/s/shards/00"  # with settings.shards = 1, every row lives here


# --------------------------------------------------------------------------- pure helpers


def test_snapshot_bytes_are_the_canonical_form():
    """A snapshot is assembled from the canonical bytes of each row (no
    re-encoding of the whole shard): the result is exactly the JCS of the
    document, member order by UTF-16 code units included."""
    rows = {
        "b": {"data": {"x": 1, "é": [1, 2.5, None]}, "row_version": 2, "content_version": 1},
        "a/z": {"data": {"s": "\u2028\U0001f600"}, "row_version": 1, "content_version": 1},
        "\U0001f600": {"data": {}, "row_version": 3, "content_version": 3},
        "\uff61": {"data": {"k": True}, "row_version": 1, "content_version": 1},
    }
    floors = {"": 3, "net": 7}
    assembled = s3._jcs_object({
        "floors": canonicalize(floors),
        "rows": s3._jcs_object({a: canonicalize(r) for a, r in rows.items()}),
    })
    assert assembled == canonicalize({"floors": floors, "rows": rows})


def test_a_read_generation_keeps_each_row_as_its_canonical_bytes():
    """A fetched generation is not re-encoded: each row is the exact text of
    its value in the body, which is canonical since every generation is
    written canonical; a body in another form still reads (its rows decode
    to the same values); anything else is not a shard generation."""
    rows = {
        "b": {"data": {"x": 1, "é": [1, 2.5, None]}, "row_version": 2, "content_version": 1},
        "\U0001f600": {"data": {"s": "\"}\\"}, "row_version": 3, "content_version": 3},
    }
    snap = s3._parse_gen(canonicalize({"floors": {"": 3}, "rows": rows}))
    assert snap.base is None and snap.floors == {"": 3}
    assert snap.rows == {a: (r["row_version"], r["content_version"], canonicalize(r))
                         for a, r in rows.items()}
    delta = s3._parse_gen(canonicalize(
        {"delta": {"base": 4, "floors": {"net": 1}, "rows": {"b": rows["b"], "gone": None}}}))
    assert delta.base == 4 and delta.floors == {"net": 1}
    assert delta.rows == {"b": (2, 1, canonicalize(rows["b"])), "gone": None}
    loose = s3._parse_gen(json.dumps({"rows": rows, "floors": {}}, indent=2).encode())
    assert {a: json.loads(e[2]) for a, e in loose.rows.items()} == rows
    assert s3._parse_gen(b' { "floors" : { } , "rows" : { } } ').rows == {}
    for bad in (b"[]", b'{"rows": {"a": 1}}', b'{"delta": {"rows": {}}}', b'{"rows": {', b"\xff"):
        with pytest.raises((ValueError, KeyError, TypeError)):
            s3._parse_gen(bad)


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def url():
    import boto3
    from botocore.exceptions import ClientError

    os.environ.setdefault("AWS_ACCESS_KEY_ID", os.environ.get("BULDOZ_TEST_S3_ACCESS_KEY", "buldoz"))
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", os.environ.get("BULDOZ_TEST_S3_SECRET_KEY", "buldoz-secret"))
    try:
        boto3.client("s3", endpoint_url=ENDPOINT, region_name="us-east-1").create_bucket(Bucket=BUCKET)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
            raise
    return f"s3://{BUCKET}/delta-{uuid.uuid4().hex[:12]}?endpoint={ENDPOINT}&region=us-east-1"


def _init(url, **settings) -> S3Store:
    return S3Store.init(url, {"settings": {"shards": 1, **settings}}, test_mode=True)


def _chain(store: S3Store, prefix: str = SHARD) -> list[tuple[int, dict]]:
    """(generation, body) of every generation of a chain, oldest first, read raw."""
    out = []
    for key, _ in store._list_gens(prefix):
        body = store._s3.get_object(Bucket=store.bucket, Key=key)["Body"].read()
        out.append((s3._gen_of(key), json.loads(body)))
    return out


def _kinds(store: S3Store, prefix: str = SHARD) -> str:
    """The chain as a string: S for a snapshot, d for a delta."""
    return "".join("d" if "delta" in body else "S" for _, body in _chain(store, prefix))


def _rows(store: S3Store) -> dict[str, tuple]:
    return {r.address: (r.data, r.row_version, r.content_version)
            for r in store.list_resources("s", include_gone=True)}


class CrashBefore:
    """The process dies right before the PUT of the generation ``when`` picks."""

    class Crash(Exception):
        pass

    def __init__(self, real, when):
        self.real, self.when = real, when

    def __getattr__(self, name):
        return getattr(self.real, name)

    def put_object(self, **kwargs):
        if self.when(kwargs):
            raise self.Crash(kwargs["Key"])
        return self.real.put_object(**kwargs)


class CrashAfter(CrashBefore):
    """The process dies right after the PUT of the generation ``when`` picks."""

    def put_object(self, **kwargs):
        response = self.real.put_object(**kwargs)
        if self.when(kwargs):
            raise self.Crash(kwargs["Key"])
        return response


def _is_snapshot(kwargs) -> bool:
    return "/shards/" in kwargs["Key"] and b'"delta"' not in kwargs["Body"]


def _is_delta(kwargs) -> bool:
    return "/shards/" in kwargs["Key"] and b'"delta"' in kwargs["Body"]


# --------------------------------------------------------------------------- fold and compaction


@needs_s3
def test_fold_matches_a_model_across_snapshots(url):
    """Random creates, updates, observation-only writes and deletes in one
    shard: a fresh process (cold fold), the writer (warm, incremental fold) and
    a reader that keeps its folded state between reads all see the model."""
    rng = random.Random(1222)
    st = _init(url, snapshot_every=3)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    warm_reader = S3Store.open(url)
    model: dict[str, tuple] = {}
    for step in range(60):
        address = f"r{rng.randrange(8)}"
        current = model.get(address)
        if current is None:
            row = st.put_resource("s", address, {"step": step}, None, fence)
        elif rng.random() < 0.25:
            st.delete_resource("s", address, current[1], fence)
            del model[address]
            row = None
        else:
            row = st.put_resource("s", address, {"step": step, "n": [step] * 3}, current[1], fence,
                                  observation_only=rng.random() < 0.3)
        if row is not None:
            model[address] = (row.data, row.row_version, row.content_version)
        if step % 7 == 0:
            assert _rows(warm_reader) == model
    assert _rows(st) == model
    assert _rows(S3Store.open(url)) == model
    for address, (data, rv, cv) in model.items():
        got = S3Store.open(url).get_resource("s", address)
        assert (got.data, got.row_version, got.content_version) == (data, rv, cv)
    kinds = _kinds(st)
    assert "S" in kinds[1:] and "d" in kinds  # both kinds were written, a snapshot after the first


@needs_s3
def test_a_snapshot_every_k_deltas(url):
    st = _init(url, snapshot_every=4, history_generations=100)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence  # generation 1: the floor (snapshot)
    for i in range(14):
        st.put_resource("s", f"a{i}", {"i": i}, None, fence)
    assert _kinds(st) == "Sdddd" "Sdddd" "Sdddd"
    chain = _chain(st)
    for gen, body in chain:
        if "delta" in body:
            base = max(g for g, b in chain if g < gen and "delta" not in b)
            assert body["delta"]["base"] == base
            assert body["delta"]["floors"] == {"": fence}  # the floors travel with every generation
            assert len(body["delta"]["rows"]) == 1  # a delta holds the rows it changes, nothing else
    assert sorted(chain[-1][1]["delta"]["rows"]) == ["a13"]
    assert len(_rows(S3Store.open(url))) == 14


@needs_s3
def test_a_snapshot_once_the_deltas_pass_b_bytes(url):
    st = _init(url, snapshot_every=100, snapshot_bytes=1500, history_generations=100)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    for i in range(6):  # generation 1 is the floor
        st.put_resource("s", f"a{i}", {"pad": "x" * 600}, None, fence)  # ~700 bytes a delta
    assert _kinds(st) == "Sdd" "Sdd" "S"
    assert len(_rows(S3Store.open(url))) == 6


@needs_s3
def test_release_compacts_the_shards_this_writer_left_deltas_in(url):
    """When a writer releases its lease it tops each shard it left deltas in
    with a snapshot (no row changes), so the next reader — a plan — needs one
    GET a shard. Shards whose newest generation is a snapshot are left alone."""
    st = S3Store.init(url, {"settings": {"shards": 2, "snapshot_every": 8}}, test_mode=True)
    lease = st.acquire("s", "", "exclusive", {"run_id": "r1"})
    for i in range(5):
        st.put_resource("s", f"a{i}", {"i": i}, None, lease.fence)
    before = {p: _kinds(st, p) for p in ("stacks/s/shards/00", "stacks/s/shards/01")}
    assert all(k.endswith("d") for k in before.values())
    st.release(lease)
    after = {p: _kinds(st, p) for p in before}
    assert after == {p: k + "S" for p, k in before.items()}
    snapshot = _chain(st, "stacks/s/shards/00")[-1][1]
    assert snapshot["floors"] == {"": lease.fence}
    reader = S3Store.open(url)
    real, gets = reader._s3, []

    class Counting:
        def __getattr__(self, name):
            return getattr(real, name)

        def get_object(self, **kwargs):
            gets.append(kwargs["Key"])
            return real.get_object(**kwargs)

    reader._s3 = Counting()
    assert sorted(_rows(reader)) == [f"a{i}" for i in range(5)]
    assert len(gets) == 2  # one a shard
    lease = st.acquire("s", "", "exclusive", {"run_id": "r2"})  # floors: a delta in each shard
    st.release(lease)  # a floor raise is a delta too: compacted
    assert all(_kinds(st, p).endswith("dS") for p in before)
    lease = st.acquire("s", "x", "shared", {"run_id": "r3"})
    st.release(lease)  # nothing written: nothing compacted
    assert all(_kinds(st, p).endswith("dS") for p in before)


@needs_s3
def test_a_raised_floor_is_a_delta_and_still_fences(url):
    st = _init(url, snapshot_every=8)
    old = st.acquire("s", "net", "exclusive", {"run_id": "r1"}, ttl_s=0.01)
    st.put_resource("s", "net/a", {"v": 1}, None, old.fence)
    other = S3Store.open(url)
    import time

    time.sleep(1.1)  # store time has whole seconds
    new = other.acquire("s", "net", "exclusive", {"run_id": "r2"})
    assert _kinds(st) == "Sdd"  # floor, row, raised floor
    with pytest.raises(LeaseLost):
        st.put_resource("s", "net/b", {"v": 1}, None, old.fence)  # warm writer: folds the raise first
    other.put_resource("s", "net/b", {"v": 2}, None, new.fence)
    assert {a: d for a, (d, _, _) in _rows(S3Store.open(url)).items()} == {"net/a": {"v": 1}, "net/b": {"v": 2}}


@needs_s3
def test_cas_conflicts_are_judged_on_the_folded_row(url):
    st = _init(url, snapshot_every=2)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    row = st.put_resource("s", "a", {"v": 1}, None, fence)
    other = S3Store.open(url)
    for n in range(5):  # crosses snapshots
        other.put_resource("s", "a", {"v": n + 2}, row.row_version + n, fence)
    with pytest.raises(Conflict) as info:
        st.put_resource("s", "a", {"v": "stale"}, row.row_version, fence)
    assert info.value.details["current_version"] == 6
    with pytest.raises(Conflict):
        st.put_resource("s", "a", {"v": "dup"}, None, fence)
    other.delete_resource("s", "a", 6, fence)
    with pytest.raises(NotFound):
        st.get_resource("s", "a")


@needs_s3
def test_returned_rows_are_copies_of_the_folded_state(url):
    """Readers keep the folded rows between calls: a caller changing the data
    it got (or gave) must not change what the next read returns."""
    st = _init(url)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    data = {"v": {"deep": 1}}
    st.put_resource("s", "a", data, None, fence)
    data["v"]["deep"] = "changed after the write"
    got = st.get_resource("s", "a")
    got.data["v"]["deep"] = "changed after the read"
    st.list_resources("s")[0].data["v"]["deep"] = "changed after the list"
    assert st.get_resource("s", "a").data == {"v": {"deep": 1}}
    assert st.list_resources("s")[0].data == {"v": {"deep": 1}}


# --------------------------------------------------------------------------- GC


def _collect_at_once(monkeypatch):
    """GC deletes a generation as soon as the next one exists (Last-Modified
    may have sub-second precision where Date has whole seconds: a negative age)."""
    monkeypatch.setattr(s3, "_GC_AGE_S", -5.0)
    monkeypatch.setattr(s3, "_GC_MARGIN_S", -5.0)


@needs_s3
def test_gc_never_deletes_what_the_newest_folds_onto(url, monkeypatch):
    """History shorter than the delta run, GC age 0: GC deletes up to the
    latest snapshot and never past it, so a cold reader always folds."""
    _collect_at_once(monkeypatch)
    st = _init(url, snapshot_every=6, history_generations=2)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    model = {}
    for i in range(23):
        row = st.put_resource("s", f"a{i % 9}", {"i": i}, model.get(f"a{i % 9}"), fence)
        model[f"a{i % 9}"] = row.row_version
        chain = _chain(st)
        gens = [g for g, _ in chain]
        newest = chain[-1]
        base = newest[0] if "delta" not in newest[1] else newest[1]["delta"]["base"]
        assert gens[0] <= base and gens == list(range(gens[0], newest[0] + 1)), gens  # contiguous from the base
        assert "delta" not in dict(chain)[base]
        assert {a: rv for a, (_, rv, _) in _rows(S3Store.open(url)).items()} == model
    assert gens[0] > 1  # and it did collect


@needs_s3
def test_a_reader_folding_while_gc_deletes_its_generations_re_lists(url, monkeypatch):
    """A cold reader lists a delta chain; before it fetches the generations,
    another writer compacts and GC deletes them: the reader re-lists and folds
    the new snapshot."""
    _collect_at_once(monkeypatch)
    st = _init(url, snapshot_every=3, history_generations=1)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    for i in range(3):
        st.put_resource("s", f"a{i}", {"i": i}, None, fence)  # S d d d
    reader = S3Store.open(url)
    real = reader._s3
    fired = []

    class CollectFirst:
        def __getattr__(self, name):
            return getattr(real, name)

        def get_object(self, **kwargs):
            if not fired and "/shards/" in kwargs["Key"]:
                fired.append(1)
                st.put_resource("s", "a3", {"i": 3}, None, fence)  # snapshot 5: GC deletes 1..4
                st.put_resource("s", "a4", {"i": 4}, None, fence)
            return real.get_object(**kwargs)

    reader._s3 = CollectFirst()
    assert sorted(_rows(reader)) == ["a0", "a1", "a2", "a3", "a4"]
    assert fired and _kinds(st).startswith("S")


# --------------------------------------------------------------------------- crashes


@needs_s3
def test_crash_after_the_kth_delta_then_the_next_writer_compacts(url):
    """A writer dies right after the PUT of the K-th delta (before it could
    remember or collect anything); another dies right before the PUT of the
    snapshot that should follow. The chain stays readable at K deltas and the
    next writer, a fresh process, compacts."""
    st = _init(url, snapshot_every=3, history_generations=100)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    st.put_resource("s", "a0", {"i": 0}, None, fence)
    st.put_resource("s", "a1", {"i": 1}, None, fence)
    st._s3 = CrashAfter(st._s3, _is_delta)
    with pytest.raises(CrashAfter.Crash):
        st.put_resource("s", "a2", {"i": 2}, None, fence)
    assert _kinds(S3Store.open(url)) == "Sddd"
    dying = S3Store.open(url)
    dying._s3 = CrashBefore(dying._s3, _is_snapshot)
    with pytest.raises(CrashBefore.Crash):
        dying.put_resource("s", "a3", {"i": 3}, None, fence)
    fresh = S3Store.open(url)
    assert sorted(_rows(fresh)) == ["a0", "a1", "a2"]
    fresh.put_resource("s", "a3", {"i": 3}, None, fence)
    assert _kinds(fresh) == "Sddd" "S"
    assert sorted(_rows(S3Store.open(url))) == ["a0", "a1", "a2", "a3"]


# --------------------------------------------------------------------------- concurrency


class RaceBefore:
    """The store's S3 client: right before the first PUT ``when`` picks,
    another process's write ``race()`` runs (and wins that generation)."""

    def __init__(self, real, when, race):
        self.real, self.when, self.race = real, when, race

    def __getattr__(self, name):
        return getattr(self.real, name)

    def put_object(self, **kwargs):
        if self.race is not None and self.when(kwargs):
            race, self.race = self.race, None
            race()
        return self.real.put_object(**kwargs)


@needs_s3
def test_a_writer_racing_a_compaction_loses_and_retries_on_top(url):
    """Both orders, made by the bytes rule (a large row makes its write a
    snapshot, a small one a delta): A's snapshot loses generation n+1 to B's
    delta, then A's delta loses n+1 to B's snapshot. The loser re-reads,
    folds the winner and lands on top of it; nothing is lost."""
    st = _init(url, snapshot_every=100, snapshot_bytes=2000, history_generations=100)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence  # 1 S
    st.put_resource("s", "a0", {"i": 0}, None, fence)                 # 2 d
    other = S3Store.open(url)
    big = {"pad": "x" * 3000}
    real = st._s3

    st._s3 = RaceBefore(real, _is_snapshot, lambda: other.put_resource("s", "b0", {"i": 0}, None, fence))
    st.put_resource("s", "big0", big, None, fence)  # wants snapshot 3; B's delta 3 wins; A: snapshot 4
    assert st._s3.race is None
    assert _kinds(st) == "Sdd" "S"
    assert sorted(_chain(st)[-1][1]["rows"]) == ["a0", "b0", "big0"]  # the snapshot folded B's delta

    st._s3 = RaceBefore(real, _is_delta, lambda: other.put_resource("s", "big1", big, None, fence))
    st.put_resource("s", "a1", {"i": 1}, None, fence)  # wants delta 5; B's snapshot 5 wins; A: delta 6
    assert st._s3.race is None
    st._s3 = real
    assert _kinds(st) == "SddS" "Sd"
    assert _chain(st)[-1][1]["delta"]["base"] == 5
    assert sorted(_rows(S3Store.open(url))) == ["a0", "a1", "b0", "big0", "big1"]
    assert sorted(_rows(st)) == sorted(_rows(other)) == ["a0", "a1", "b0", "big0", "big1"]


@needs_s3
def test_concurrent_writers_across_compactions_lose_nothing(url):
    """Four processes, distinct rows of one shard, K = 2 (a compaction every
    third write): every update lands, versions count every write."""
    _init(url, snapshot_every=2)
    stores = [S3Store.open(url) for _ in range(4)]
    fence = stores[0].acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    errors = []

    def work(i, st):
        try:
            for k in range(3):
                version = None
                for n in range(4):
                    version = st.put_resource("s", f"w{i}/k{k}", {"n": n}, version, fence).row_version
        except Exception as exc:  # noqa: BLE001 - any failure is a finding
            errors.append(repr(exc))

    threads = [threading.Thread(target=work, args=(i, st)) for i, st in enumerate(stores)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    rows = _rows(S3Store.open(url))
    assert len(rows) == 12 and all(data == {"n": 3} and rv == 4 for data, rv, _ in rows.values())


# --------------------------------------------------------------------------- old layout


def _old_layout_store(url) -> S3Store:
    """A store as an engine before delta generations left it: meta without
    ``layout_version`` and shard generations that are whole documents
    ({floors, rows})."""
    st = _init(url)
    meta, version = st.meta()
    st.put_meta({k: v for k, v in meta.items() if k != "layout_version"}, version)
    rows = {"a": {"data": {"v": 1}, "row_version": 1, "content_version": 1},
            "b": {"data": {"v": 2}, "row_version": 3, "content_version": 2}}
    for gen, doc in enumerate([{"floors": {"": 1}, "rows": {}}, {"floors": {"": 1}, "rows": rows}], start=1):
        st._s3.put_object(Bucket=st.bucket, Key=st._gen_key(SHARD, gen), Body=canonicalize(doc),
                          IfNoneMatch="*", Metadata={s3._TOKEN: f"t{gen}", s3._PREV: f"t{gen - 1}" if gen > 1 else ""})
    return st


@needs_s3
def test_an_old_layout_shard_reads_and_migrates_lazily(url, monkeypatch):
    _old_layout_store(url)
    st = S3Store.open(url)
    assert _rows(st) == {"a": ({"v": 1}, 1, 1), "b": ({"v": 2}, 3, 2)}
    state_version = st.meta()[0]["state_version"]
    assert "layout_version" not in st.meta()[0]  # reading writes nothing
    # a floor raise or a row write: the first delta raises layout_version first
    st.put_resource("s", "a", {"v": 10}, 1, 1)
    meta = st.meta()[0]
    assert meta["layout_version"] == 2 and meta["state_version"] == state_version
    assert _kinds(st) == "SSd"
    assert _chain(st)[-1][1]["delta"]["base"] == 2  # folds onto the old document
    assert _rows(S3Store.open(url)) == {"a": ({"v": 10}, 2, 2), "b": ({"v": 2}, 3, 2)}
    # an engine that knows layout 1 only now refuses the store instead of misreading a delta
    monkeypatch.setattr(s3, "S3_LAYOUT_VERSION", 1)
    with pytest.raises(VersionTooNew, match="layout_version 2 > supported 1"):
        S3Store.open(url)


@needs_s3
def test_a_newer_layout_is_refused(url):
    """A layout this code does not know is refused with a clear error, at
    ``open`` and by a handle opened before it was raised (before it writes a
    delta); a new store starts at the current layout, row schema apart."""
    st = _init(url)
    meta, version = st.meta()
    assert meta["layout_version"] == s3.S3_LAYOUT_VERSION
    assert meta["state_version"] == SUPPORTED_STATE_VERSION
    early = S3Store.open(url)
    early._layout_version = 0  # as if it opened the store before layout 2
    st.put_meta({**meta, "layout_version": s3.S3_LAYOUT_VERSION + 1}, version)
    with pytest.raises(VersionTooNew, match=r"S3 store layout_version 3 > supported 2 .*upgrade Buldoz"):
        S3Store.open(url)
    fence = early.acquire("s", "", "exclusive", {"run_id": "r1"}).fence  # the shard's first snapshot
    with pytest.raises(VersionTooNew):
        early.put_resource("s", "a", {"v": 1}, None, fence)  # a delta: the layout is checked first
    assert _kinds(early) == "S"


@needs_s3
def test_a_delta_cannot_be_read_as_an_old_document(url):
    """For an engine that predates ``layout_version`` (it does not check it):
    a delta has neither `rows` nor `floors` at the top, so every read or write
    of old code fails (KeyError) instead of taking the delta for the whole
    shard."""
    st = _init(url)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    st.put_resource("s", "a", {"v": 1}, None, fence)
    newest = _chain(st)[-1][1]
    assert set(newest) == {"delta"}
