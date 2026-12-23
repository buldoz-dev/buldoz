"""S3 store, create-only generations under faults no store-rpc test can
inject (04 § S3 layout): a writer that stalls while its slot is
garbage-collected, a PUT whose response is lost and that botocore retries,
a crash between two objects of one operation.

Runs when ``BULDOZ_TEST_S3_ENDPOINT`` points at VersityGW (see
conformance/store/conftest.py)."""

from __future__ import annotations

import os
import time
import uuid

import pytest

from buldoz_store import s3
from buldoz_store.api import Conflict
from buldoz_store.s3 import S3Store

ENDPOINT = os.environ.get("BULDOZ_TEST_S3_ENDPOINT")
BUCKET = os.environ.get("BULDOZ_TEST_S3_BUCKET", "buldoz-test")

pytestmark = pytest.mark.skipif(not ENDPOINT, reason="BULDOZ_TEST_S3_ENDPOINT unset")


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
    return f"s3://{BUCKET}/gen-{uuid.uuid4().hex[:12]}?endpoint={ENDPOINT}&region=us-east-1"


class Hooked:
    """The store's S3 client, with a hook called before each matching PUT."""

    def __init__(self, real):
        self.real = real
        self.before_put = None  # (key, kwargs) -> None; cleared after one call

    def __getattr__(self, name):
        return getattr(self.real, name)

    def put_object(self, **kwargs):
        hook, self.before_put = self.before_put, None
        if hook is not None:
            hook(kwargs["Key"], kwargs)
        return self.real.put_object(**kwargs)


class Retried:
    """A PUT that commits but whose response is lost: botocore sends the same
    request again, which gets the 412 of its own first attempt."""

    def __init__(self, real, match: str):
        self.real, self.match = real, match

    def __getattr__(self, name):
        return getattr(self.real, name)

    def put_object(self, **kwargs):
        if self.match and self.match in kwargs["Key"]:
            self.match = ""
            self.real.put_object(**kwargs)
        return self.real.put_object(**kwargs)


def _hook(store: S3Store) -> Hooked:
    store._s3 = Hooked(store._s3)
    return store._s3


@pytest.fixture(params=["gc-age", "checked"])
def gc(request, monkeypatch):
    """``gc-age``: the default GC age, which keeps a slot from being collected
    during a short stall. ``checked``: a short GC age and a stall longer than
    it, so the slot is collected and the writer's check after its PUT must
    find that it landed behind."""
    if request.param == "checked":
        monkeypatch.setattr(s3, "_GC_AGE_S", 2.0)
        monkeypatch.setattr(s3, "_GC_MARGIN_S", 1.5)
    return request.param


def _stall(gc, other_writes):
    """A hook: while this writer is stalled before its PUT, others write 20
    generations; with ``checked``, the stall outlasts the GC age and one more
    write collects the oldest of them (our slot included)."""
    def hook(key, kwargs):
        other_writes(20)
        if gc == "checked":
            time.sleep(2.5)
            other_writes(1)
    return hook


# --------------------------------------------------------------------------- stalled writer + GC


def _many_row_writes(url):
    other = S3Store.open(url)

    def write(n):
        for _ in range(n):
            r = other.get_resource("s", "a")
            other.put_resource("s", "a", {"v": r.data["v"] + 1}, r.row_version, 1)
    return write


def test_stalled_row_write_is_not_lost_behind_collected_generations(url, gc):
    st = S3Store.init(url, test_mode=True)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    assert fence == 1
    st.put_resource("s", "a", {"v": 0}, None, fence)
    row = st.get_resource("s", "a")
    _hook(st).before_put = _stall(gc, _many_row_writes(url))
    # its slot (gen n+1) is collected while it stalls: the PUT "succeeds" behind
    # the newest generation; the write must not be reported as done
    with pytest.raises(Conflict):
        st.put_resource("s", "a", {"v": "A"}, row.row_version, fence)
    now = S3Store.open(url).get_resource("s", "a")
    extra = 1 if gc == "checked" else 0
    assert now.data == {"v": 20 + extra} and now.row_version == 21 + extra
    _assert_no_dead_generation(url, "stacks/s/shards", "A")


def test_stalled_update_retries_on_the_newest_generation(url, gc):
    """An unconditional update (`_update` loop: floors, leases, run status)
    redone on top of the newest generation, not lost."""
    st = S3Store.init(url, test_mode=True)
    st.acquire("s", "", "exclusive", {"run_id": "r1"})
    st.put_resource("s", "a", {"v": 0}, None, 1)
    _hook(st).before_put = _stall(gc, _many_row_writes(url))
    st.raw_put_resource("s", "a", {"v": "A"})  # mutate re-runs on the newest content
    now = S3Store.open(url).get_resource("s", "a")
    assert now.data == {"v": "A"} and now.row_version == (23 if gc == "checked" else 22)


def test_stalled_put_meta_conflicts(url, gc):
    st = S3Store.init(url, test_mode=True)
    meta, version = st.meta()
    other = S3Store.open(url)

    def writes(n):
        for _ in range(n):
            m, v = other.meta()
            other.put_meta({**m, "n": m.get("n", 0) + 1}, v)
    _hook(st).before_put = _stall(gc, writes)
    with pytest.raises(Conflict):
        st.put_meta({**meta, "n": "A"}, version)
    assert S3Store.open(url).meta()[0]["n"] == (21 if gc == "checked" else 20)
    _assert_no_dead_generation(url, "meta", '"n":"A"')


def test_stalled_update_journal_conflicts(url, gc):
    st = S3Store.init(url, test_mode=True)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    st.begin_run({"run_id": "r1", "stack": "s"})
    st.append_journal({"run_id": "r1", "seq": 1, "stack": "s", "address": "a", "op": "create"}, fence)
    other = S3Store.open(url)

    def writes(n):
        for _ in range(n):
            entry, version = other.get_journal("r1", 1)
            other.update_journal("r1", 1, {"note": entry.get("note", 0) + 1}, version, fence)
    _hook(st).before_put = _stall(gc, writes)
    with pytest.raises(Conflict):
        st.update_journal("r1", 1, {"status": "done"}, 1, fence)
    entry, version = S3Store.open(url).get_journal("r1", 1)
    extra = 1 if gc == "checked" else 0
    assert entry["status"] == "intent" and entry["note"] == 20 + extra and version == 21 + extra


def test_stalled_put_exports_conflicts(url, gc):
    st = S3Store.init(url, test_mode=True)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    st.put_exports("s", {"n": 0}, None, fence)
    other = S3Store.open(url)

    def writes(n):
        for _ in range(n):
            exports, version = other.get_exports("s")
            other.put_exports("s", {"n": exports["n"] + 1}, version, fence)
    _hook(st).before_put = _stall(gc, writes)
    with pytest.raises(Conflict):
        st.put_exports("s", {"n": "A"}, 1, fence)
    extra = 1 if gc == "checked" else 0
    assert S3Store.open(url).get_exports("s") == ({"n": 20 + extra}, 21 + extra)


def test_a_write_others_built_on_before_the_check_is_kept(url, monkeypatch):
    """Between our PUT and our check, another writer creates n+2 on top of
    ours: our write is in the chain (its content carried on), so a success."""
    monkeypatch.setattr(s3, "_GC_AGE_S", 0.0)  # every write is checked
    monkeypatch.setattr(s3, "_GC_MARGIN_S", 0.0)
    st = S3Store.init(url, test_mode=True)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    st.put_resource("s", "a", {"v": 0}, None, fence)
    other = S3Store.open(url)
    real = st._s3
    calls = []

    class BuiltOnBeforeCheck:
        def __getattr__(self, name):
            return getattr(real, name)

        def list_objects_v2(self, **kwargs):
            # the check after our PUT (a shard read with a folded state lists
            # StartAfter too, without MaxKeys)
            if "StartAfter" in kwargs and "MaxKeys" in kwargs and not calls:
                calls.append(1)
                other.put_resource("s", "a", {"v": "B"}, 2, fence)
            return real.list_objects_v2(**kwargs)

    st._s3 = BuiltOnBeforeCheck()
    row = st.put_resource("s", "a", {"v": "A"}, 1, fence)
    assert calls and row.row_version == 2
    assert S3Store.open(url).get_resource("s", "a").data == {"v": "B"}


# --------------------------------------------------------------------------- retried PUT (response lost)


def test_retried_put_of_a_lease_is_ours_not_locked(url):
    st = S3Store.init(url, test_mode=True)
    st._s3 = Retried(st._s3, "/leases/")
    lease = st.acquire("s", "", "exclusive", {"run_id": "r1"})
    record = st._latest("stacks/s/leases")[1]
    assert [x["fence"] for x in record["leases"]] == [lease.fence]


@pytest.mark.parametrize("match", ["/shards/", "/runs/", "/journal/", "/meta/", "/exports/"])
def test_retried_create_only_write_is_ours(url, match):
    st = S3Store.init(url, test_mode=True)
    fence = st.acquire("s", "", "exclusive", {"run_id": "r1"}).fence
    st._s3 = Retried(st._s3, match)
    st.begin_run({"run_id": "r1", "stack": "s", "plan_hash": "sha256:abc"})
    st.put_resource("s", "a", {"v": 1}, None, fence)
    st.append_journal({"run_id": "r1", "seq": 1, "stack": "s", "address": "a", "op": "create"}, fence)
    st.update_journal("r1", 1, {"status": "done"}, 1, fence)
    meta, version = st.meta()
    st.put_meta({**meta, "x": 1}, version)
    st.put_exports("s", {"url": "A"}, None, fence)
    assert st._s3.match == ""  # the fault was injected
    fresh = S3Store.open(url)
    assert fresh.get_resource("s", "a").data == {"v": 1}
    assert fresh.get_journal("r1", 1)[0]["status"] == "done"
    assert fresh.find_run("sha256:abc")["run_id"] == "r1"
    assert fresh.meta()[0]["x"] == 1
    assert fresh.get_exports("s") == ({"url": "A"}, 1)


def test_retried_init_is_not_already_initialized(url):
    class RetriedClient(S3Store):  # init builds its own store object
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._s3 = Retried(self._s3, "/meta/")

    store = RetriedClient.init(url, test_mode=True)
    assert store._s3.match == ""
    assert S3Store.open(url).meta()[0]["store_id"] == store.meta()[0]["store_id"]


def _assert_no_dead_generation(url, chain, marker):
    """The generation that landed behind was deleted (never read anyway)."""
    store = S3Store.open(url)
    _, prefixes = store._list(chain, delimiter="/") if chain.endswith("shards") else ([], [chain])
    for prefix in prefixes:
        prefix = prefix.rstrip("/").removeprefix(store.prefix + "/")
        for key, _ in store._list_gens(prefix):
            body = store._s3.get_object(Bucket=store.bucket, Key=key)["Body"].read().decode()
            assert marker not in body, key


# --------------------------------------------------------------------------- crash between two objects


class Crash(Exception):
    pass


class CrashAfter:
    """The process dies right after the PUT of a key containing ``match``."""

    def __init__(self, real, match: str):
        self.real, self.match = real, match

    def __getattr__(self, name):
        return getattr(self.real, name)

    def put_object(self, **kwargs):
        response = self.real.put_object(**kwargs)
        if self.match in kwargs["Key"]:
            raise Crash(kwargs["Key"])
        return response


def test_a_journal_entry_is_never_written_before_its_run_index(url):
    """A move's entry lives in the destination stack, whose run index the run
    has no marker in yet: a crash right after the entry's PUT must not leave
    an entry open_journal cannot find (04 § S3 layout, Journal)."""
    st = S3Store.init(url, test_mode=True)
    st.begin_run({"run_id": "r1", "stack": "src"})
    st._s3 = CrashAfter(st._s3, "/journal/")
    with pytest.raises(Crash):
        st.append_journal({"run_id": "r1", "seq": 1, "stack": "dst", "address": "a", "op": "move"}, 0)
    assert [(e["run_id"], e["seq"]) for e in S3Store.open(url).open_journal("dst")] == [("r1", 1)]
