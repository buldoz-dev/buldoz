"""RB-10…RB-13 (07 § E, proposal): the owner sweep of `state rebuild` against
a provider of ~1,700 types (buldoz-aws nightly: ~584 sequential listings,
~3 minutes, throttled). The fake grows a wide registry (clones of
fake:TaggedLate), a tag index (`owned_types`, 05) and call latency with an
in-flight count (`control.latency` / `control.inflight`)."""

from __future__ import annotations

import contextlib
import shutil
from pathlib import Path
from typing import Any

import pytest
from backend.conftest import REGISTRY, fake_daemon

import adapter
from buldoz_engine.backend import BackendClient
from buldoz_engine.environment import registry_env
from buldoz_fake.client import FakeCloudClient
from rebuild.conftest import INSTANCE, STACK, Rebuild, assert_done

AWS_TYPES = 1700  # types of the AWS provider (Cloud Control): RB-10 at that scale
WIDE = 300  # wide types elsewhere (a sequential sweep of the fake costs ~5 ms per type)
OWNED = (7, 120, 250)  # wide types holding an object of the stack
FOREIGN = 99  # a wide type holding another stack's object only


def _wide(i: int) -> str:
    return f"fake:Wide{i:04d}"


@pytest.fixture(scope="module")
def wide_registry(tmp_path_factory):
    """``registry(n)``: the fake registry plus ``n`` list-capable tagged types (built once per size)."""
    built: dict[int, Path] = {}

    def registry(n: int) -> Path:
        if n in built:
            return built[n]
        bundle = adapter.open_bundle(str(REGISTRY))
        entries = [bundle.entry(t) for t in bundle.types()]
        template = bundle.entry("fake:TaggedLate")
        for i in range(n):
            entry = {**template, "type": _wide(i), "description": f"wide type {i} (rebuild sweep)",
                     "observe": {**template["observe"], "list_operation": f"fake:ListWide{i:04d}s",
                                 "read_operation": f"fake:GetWide{i:04d}"}}
            entry.pop("api_calls", None)
            entries.append(entry)
        out = tmp_path_factory.mktemp(f"wide{n}") / "registry"
        adapter.build_bundle(str(out), bundle.ns, f"{bundle.version}-wide{n}", entries)
        for side in ("normalizers", "provenance.json"):
            src = REGISTRY / side
            if src.is_dir() and not (out / side).exists():
                shutil.copytree(src, out / side)
        built[n] = out
        return out

    return registry


@pytest.fixture
def make_wide(tmp_path, wide_registry):
    """``make_wide(n)``: a Rebuild harness on a daemon serving ``n`` wide types."""
    with contextlib.ExitStack() as stack:
        def make(n: int = WIDE) -> Rebuild:
            registry = wide_registry(n)
            sock = stack.enter_context(fake_daemon(registry))
            control = stack.enter_context(FakeCloudClient(sock))
            return Rebuild(tmp_path, sock, control, registry=registry)

        yield make


@pytest.fixture
def wide(make_wide) -> Rebuild:
    return make_wide()


def _seed(wide: Rebuild) -> dict[str, dict[str, Any]]:
    """Every base fake type through all_types.py, objects of the stack in the
    OWNED wide types and another stack's object in FOREIGN; then the store
    is lost. Returns the lost rows."""
    assert_done(wide.run("all_types.py"))
    store_id = wide.store_id()

    def tags(stack: str, address: str) -> list[dict[str, str]]:
        return [{"Key": "buldoz:managed-by", "Value": store_id}, {"Key": "buldoz:stack", "Value": stack},
                {"Key": "buldoz:address", "Value": address}]

    for i in OWNED:
        wide.control.control("create", instance=INSTANCE, type=_wide(i),
                             properties={"Description": f"wide {i}", "Tags": tags(STACK, f"wide-{i}")})
    wide.control.control("create", instance=INSTANCE, type=_wide(FOREIGN),
                         properties={"Description": "not ours", "Tags": tags("other", f"wide-{FOREIGN}")})
    return wide.lose_state()


def _since(wide: Rebuild) -> int:
    calls = wide.control.control("calls")
    return calls[-1]["seq"] if calls else 0


def _owner_lists(wide: Rebuild, since: int) -> list[str]:
    return [c["type"] for c in wide.control.control("calls", since=since)
            if c["op"] == "list" and c.get("selector") == "by_owner"]


def _outcome(report: dict[str, Any]) -> dict[str, Any]:
    """The report without how the sweep ran."""
    return {k: v for k, v in report.items() if k not in ("search", "run_id")}


SEQUENTIAL = {"owner_index": False, "max_inflight": {"fake": 1}}  # the sweep before RB-10


# --------------------------------------------------------------------------- RB-10


@pytest.mark.parametrize(("with_ir", "types"), [(False, AWS_TYPES), (True, WIDE)], ids=["markers", "program"])
def test_rb10_tag_index_lists_only_owned_types(make_wide, with_ir, types):
    wide = make_wide(types)
    lost = _seed(wide)
    program = "all_types.py" if with_ir else None
    backends = None if with_ir else wide.backends(lost)

    seq = _since(wide)
    before = wide.rebuild(program, backends=backends, dry_run=True, settings=SEQUENTIAL)
    listed_before = _owner_lists(wide, seq)
    seq = _since(wide)
    after = wide.rebuild(program, backends=backends, dry_run=True)
    calls_after = wide.control.control("calls", since=seq)
    listed_after = _owner_lists(wide, seq)

    # same answer as the sequential, type-by-type sweep
    assert _outcome(after) == _outcome(before)
    rows = {r["address"]: r for r in after["rows"]}
    assert {f"wide-{i}" for i in OWNED} <= set(rows)
    assert f"wide-{FOREIGN}" not in rows
    if not with_ir:  # natural-key-only types need the program; the rule is `?<digest>`
        assert {a for a in rows if not a.startswith("?")} == {
            "tagged", "late", "named", "comp", "parent", "group", "slow", "secret"} | {f"wide-{i}" for i in OWNED}

    # before: every list-capable tagged type, one by one; after: one index call,
    # then only the types holding the stack's objects
    assert len(listed_before) == len(set(listed_before)) >= types
    [index_call] = [c for c in calls_after if c["op"] == "owned_types"]
    owned = {"fake:Tagged", "fake:TaggedLate", "fake:Named", "fake:Composite", "fake:Parent", "fake:Additive",
             "fake:Slow", "fake:Secretive"} | {_wide(i) for i in OWNED}
    assert sorted(listed_after) == sorted(owned)
    assert _wide(FOREIGN) not in listed_after  # RB-05: another stack's object does not make a type ours
    [search] = after["search"]["backends"].values()
    assert search["owner_index"] == "used" and search["listed"] == len(owned)
    assert search["eligible"] == len(listed_before)
    assert [b["owner_index"] for b in before["search"]["backends"].values()] == ["disabled"]


# --------------------------------------------------------------------------- RB-11


def test_rb11_listings_run_concurrently_within_max_inflight(wide):
    lost = _seed(wide)
    backends = wide.backends(lost)
    wide.control.control("latency", op="list", seconds=0.002)
    wide.control.control("inflight", reset=True)

    sequential = wide.rebuild(None, backends=backends, dry_run=True, settings=SEQUENTIAL)
    assert wide.control.control("inflight", reset=True)["list"] == 1
    assert sequential["search"]["peak_inflight"] == {"fake": 1}

    # concurrency must show even on a loaded machine (parallel test workers): longer listings
    wide.control.control("latency", op="list", seconds=0.01)
    capped = wide.rebuild(None, backends=backends, dry_run=True,
                          settings={"owner_index": False, "max_inflight": {"fake": 4}})
    assert _outcome(capped) == _outcome(sequential)
    assert 1 < capped["search"]["peak_inflight"]["fake"] <= 4
    assert 1 < wide.control.control("inflight", reset=True)["list"] <= 4  # what the cloud saw
    [info] = capped["search"]["backends"].values()
    assert capped["search"]["requests"] == info["listed"] == info["eligible"]

    # no setting: the provider's own cap (fake Describe.concurrency.max_inflight = 32)
    free = wide.rebuild(None, backends=backends, dry_run=True, settings={"owner_index": False})
    assert _outcome(free) == _outcome(sequential)
    assert 4 < free["search"]["peak_inflight"]["fake"] <= 32
    assert wide.control.control("inflight")["list"] <= 32


# --------------------------------------------------------------------------- RB-12


def test_rb12_throttled_listings_are_retried(wide):
    lost = _seed(wide)
    backends = wide.backends(lost)
    expected = wide.rebuild(None, backends=backends, dry_run=True)
    wide.control.control("fail", op="list", type=_wide(OWNED[0]), times=3,
                         error={"class": "Throttled", "code": "ThrottlingException", "retry_after": 0.01})
    report = wide.rebuild(None, backends=backends, dry_run=True)
    assert _outcome(report) == _outcome(expected)
    assert report["partial"] == []
    assert report["search"]["throttled"] == 3 and report["search"]["retries"] == 3

    # out of attempts: reported partial, as a single throttled listing was before
    wide.control.control("fail", op="list", type=_wide(OWNED[0]), times=5,
                         error={"class": "Throttled", "code": "ThrottlingException", "retry_after": 0.01})
    report = wide.rebuild(None, backends=backends, dry_run=True, settings={"max_attempts": 2})
    [partial] = report["partial"]
    assert partial["type"] == _wide(OWNED[0]) and partial["selector"] == "by_owner"
    assert partial["errors"][0]["class"] == "Throttled"
    assert f"wide-{OWNED[0]}" not in {r["address"] for r in report["rows"]}


# --------------------------------------------------------------------------- RB-16

CALL_TIMEOUT = 1.0  # the engine's ordinary call timeout in RB-16 (30 s by default)
SILENCE = 2.5 * CALL_TIMEOUT  # its silence timeout in RB-17 (OBSERVE_SILENCE_S, 60 s by default)


@contextlib.contextmanager
def _short_calls(wide: Rebuild):
    """The rebuild talks to the fake provider with a ``CALL_TIMEOUT`` call timeout
    and a ``SILENCE`` silence timeout."""
    spec = wide.providers["fake"]
    client = BackendClient("fake", spec["command"], env=registry_env("fake", wide.registry, spec["env"]),
                           plain_overlay=spec.get("plain_overlay")).start()
    client._timeout = CALL_TIMEOUT  # after the launch, which needs longer
    client._silence = SILENCE
    providers, wide.providers = wide.providers, {"fake": client}
    try:
        yield client
    finally:
        wide.providers = providers
        client.close()


def test_rb16_a_listing_outlasting_the_call_timeout_is_listed_again(wide):
    """Real AWS, buldoz-aws #53 run of 12-25: a Cloud Control ListResources (a
    handler slow once) answered after ~38 s; the owner sweep's ObserveBatch
    stream passed its 30 s deadline and the uncaught DEADLINE_EXCEEDED ended
    `state rebuild`, the sweep's other listings cancelled. A stream failing
    before its Done is a Partial of the failed RPC's class (Transient here, 05
    § observe), listed again like any Transient listing. A provider without
    `capabilities.observe_progress` (an older one): the call timeout covers the
    whole stream (RB-17 has the silence timeout)."""
    lost = _seed(wide)
    backends = wide.backends(lost)
    wide.control.control("observe_progress", on=False)
    expected = wide.rebuild(None, backends=backends, dry_run=True, settings={"owner_index": False})
    with _short_calls(wide):
        wide.control.control("latency", op="list", seconds=2.5 * CALL_TIMEOUT, times=1)
        report = wide.rebuild(None, backends=backends, dry_run=True, settings={"owner_index": False})
        assert _outcome(report) == _outcome(expected)
        assert report["partial"] == []
        assert report["search"]["retries"] == 1 and report["search"]["throttled"] == 0

        # out of attempts: that listing is reported partial, the sweep still ends
        wide.control.control("latency", op="list", seconds=2.5 * CALL_TIMEOUT, times=1)
        report = wide.rebuild(None, backends=backends, dry_run=True,
                              settings={"owner_index": False, "max_attempts": 1})
    [partial] = report["partial"]
    assert partial["selector"] == "by_owner"
    [error] = partial["errors"]
    assert (error["class"], error["raw"]["code"]) == ("Transient", "rpc:DEADLINE_EXCEEDED")
    assert {r["address"] for r in report["rows"]} <= {r["address"] for r in expected["rows"]}
    [info] = report["search"]["backends"].values()
    assert report["search"]["requests"] == info["listed"]  # every listing ran


# --------------------------------------------------------------------------- RB-17

STEP = 0.25 * CALL_TIMEOUT  # one page of a long listing: well inside both timeouts
PAGES = 12  # PAGES * STEP: longer than the call timeout and the silence timeout


def test_rb17_a_listing_that_keeps_progressing_outlasts_the_call_timeout(wide):
    """05 § observe, silence timeout (decided, Antoine 12-26): a provider
    declaring `capabilities.observe_progress` sends a Progress per page, and the
    engine ends its stream only once the silence timeout (60 s; `SILENCE`
    here) passes without any message, with no cap on total time. A listing of
    `PAGES` pages of `STEP` seconds each (longer than both timeouts) completes
    at the first attempt; one call slower than the call timeout but inside the
    silence timeout (a slow AWS call) never cuts the stream; one page silent
    longer than the silence timeout ends it `Transient` / `rpc:SILENCE`, listed
    again like any Transient listing; the same long listing from a provider
    without the capability fails its whole-stream deadline."""
    lost = _seed(wide)
    backends = wide.backends(lost)
    expected = wide.rebuild(None, backends=backends, dry_run=True, settings={"owner_index": False})
    slow = _wide(OWNED[0])
    with _short_calls(wide) as client:
        assert client.description["capabilities"]["observe_progress"] is True
        wide.control.control("list_pages", pages=PAGES, type=slow)
        wide.control.control("latency", op="list", seconds=STEP)
        seq = _since(wide)
        report = wide.rebuild(None, backends=backends, dry_run=True, settings={"owner_index": False})
        assert _outcome(report) == _outcome(expected)
        assert report["partial"] == [] and report["search"]["retries"] == 0
        pages = [c for c in wide.control.control("calls", since=seq) if c["op"] == "list" and c["type"] == slow]
        assert len(pages) == PAGES  # one stream, every page

        # one call slower than the call timeout, inside the silence timeout: the stream goes on
        wide.control.control("list_pages", pages=None, type=slow)
        wide.control.control("latency", op="list", seconds=1.5 * CALL_TIMEOUT, times=1)
        report = wide.rebuild(None, backends=backends, dry_run=True, settings={"owner_index": False})
        assert _outcome(report) == _outcome(expected)
        assert report["partial"] == [] and report["search"]["retries"] == 0

        # one page silent for longer than the silence timeout: it ends the stream
        wide.control.control("latency", op="list", seconds=SILENCE + 1.5 * CALL_TIMEOUT, times=1)
        report = wide.rebuild(None, backends=backends, dry_run=True, settings={"owner_index": False})
        assert _outcome(report) == _outcome(expected)
        assert report["partial"] == [] and report["search"]["retries"] == 1
        wide.control.control("latency", op="list", seconds=SILENCE + 1.5 * CALL_TIMEOUT, times=1)
        report = wide.rebuild(None, backends=backends, dry_run=True,
                              settings={"owner_index": False, "max_attempts": 1})
        [partial] = report["partial"]
        [error] = partial["errors"]
        assert (error["class"], error["raw"]["code"]) == ("Transient", "rpc:SILENCE")

    # an older provider (no capability): the same long listing passes the whole-stream deadline
    wide.control.control("observe_progress", on=False)
    wide.control.control("list_pages", pages=PAGES, type=slow)
    wide.control.control("latency", op="list", seconds=STEP)
    with _short_calls(wide) as client:
        assert client.description["capabilities"]["observe_progress"] is False
        report = wide.rebuild(None, backends=backends, dry_run=True,
                              settings={"owner_index": False, "max_attempts": 1})
    [partial] = report["partial"]
    assert partial["type"] == slow
    [error] = partial["errors"]
    assert (error["class"], error["raw"]["code"]) == ("Transient", "rpc:DEADLINE_EXCEEDED")


# --------------------------------------------------------------------------- RB-13


def test_rb13_without_the_index_every_type_is_listed(wide):
    lost = _seed(wide)
    backends = wide.backends(lost)
    expected = _outcome(wide.rebuild(None, backends=backends, dry_run=True, settings=SEQUENTIAL))
    [backend_id] = backends

    # a provider without the capability (an older provider): Describe says no
    wide.control.control("owned_types", on=False)
    seq = _since(wide)
    old = wide.rebuild(None, backends=backends, dry_run=True)
    assert _outcome(old) == expected
    assert old["search"]["backends"][backend_id]["owner_index"] == "unsupported"
    assert not [c for c in wide.control.control("calls", since=seq) if c["op"] == "owned_types"]
    assert len(_owner_lists(wide, seq)) == old["search"]["backends"][backend_id]["eligible"] >= WIDE

    # an index that does not cover a type: that type is still listed
    wide.control.control("owned_types", on=True, incomplete=[_wide(OWNED[1]), _wide(5)])
    seq = _since(wide)
    partial_index = wide.rebuild(None, backends=backends, dry_run=True)
    assert _outcome(partial_index) == expected
    listed = set(_owner_lists(wide, seq))
    assert {_wide(OWNED[1]), _wide(5)} <= listed and _wide(6) not in listed

    # the index fails: every type is listed, the answer is still complete
    wide.control.control("owned_types", on=True)
    wide.control.control("fail", op="owned_types", error={"class": "Forbidden", "code": "AccessDenied"})
    failed = wide.rebuild(None, backends=backends, dry_run=True)
    assert _outcome(failed) == expected
    info = failed["search"]["backends"][backend_id]
    assert info["owner_index"] == "failed" and info["error"]["class"] == "Forbidden"
    assert info["listed"] == info["eligible"]

    # a throttled index is asked again
    wide.control.control("fail", op="owned_types", times=2,
                         error={"class": "Throttled", "code": "ThrottlingException", "retry_after": 0.01})
    retried = wide.rebuild(None, backends=backends, dry_run=True)
    assert _outcome(retried) == expected
    assert retried["search"]["backends"][backend_id]["owner_index"] == "used"

    # a rebuild that writes gives the same rows as the sequential sweep
    written = wide.rebuild(None, backends=backends)
    assert written["status"] == "rebuilt" and {r["address"] for r in written["rows"]} == {
        r["address"] for r in expected["rows"]}
    assert {a: r["data"]["pid"] for a, r in wide.state().items() if a in lost} == {
        a: r["data"]["pid"] for a, r in lost.items() if a in wide.state()}
