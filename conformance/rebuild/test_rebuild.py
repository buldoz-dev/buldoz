"""RB-01…08 (07 § E, step 13). DR-07 lives in drift/test_drift.py (real
rebuild since step 13)."""

from __future__ import annotations

import shutil

import pytest
from backend.conftest import REGISTRY

import adapter
from rebuild.conftest import INSTANCE, STACK, Rebuild, assert_done, kinds, tags_of

ALL = {"tagged", "late", "named", "comp", "parent", "rule", "group", "member", "opaque", "slow", "single", "secret"}


def _rows(report):
    return {r["address"]: r for r in report["rows"]}


# --------------------------------------------------------------------------- RB-01, RB-06


def test_rb01_every_type_but_state_only_with_the_ir(rb):
    assert_done(rb.run("all_types.py"))
    lost = rb.lose_state()
    assert set(lost) == ALL

    dry = rb.rebuild("all_types.py", dry_run=True)
    assert dry["status"] == "dry_run", dry["message"]
    assert set(_rows(dry)) == ALL - {"opaque"}
    assert rb.state() == {}  # dry run: nothing written
    cov = dry["coverage"]
    assert cov["fake:Opaque"]["strategy"] == "state_only" and cov["fake:Opaque"]["not_recoverable"] == 1
    assert cov["fake:Rule"]["rederived"] == 1 and cov["fake:Member"]["rederived"] == 1
    assert all(c["conflicts"] == 0 and c["unknown_address"] == 0 for c in cov.values())

    report = rb.rebuild("all_types.py")
    assert report["status"] == "rebuilt", report["message"]
    assert set(_rows(report)) == set(_rows(dry))
    assert report["coverage"] == dry["coverage"]
    state = rb.state()
    assert set(state) == ALL - {"opaque"}
    for address, row in state.items():
        data = row["data"]
        assert data["pid"] == lost[address]["data"]["pid"], address
        assert data["applied_unknown"] is True and data["applied_inputs"] is None and data["applied_hash"] is None
        assert data["status"] == "live"
        assert data["generation"] == lost[address]["data"].get("generation", 0)
    assert adapter.store_info(rb.store_path, STACK, report["run_id"])["run"]["kind"] == "rebuild"


def test_rb01_without_the_ir(rb):
    assert_done(rb.run("all_types.py"))
    lost = rb.lose_state()
    report = rb.rebuild(None, backends=rb.backends(lost))
    assert report["status"] == "rebuilt", report["message"]
    rows = _rows(report)
    # natural-key-only types need the program (fake:Single has no owner list,
    # fake:Member no tags); fake:Rule is found through its exclusive parent
    # but its address is not knowable without the IR
    assert {a for a in rows if not a.startswith("?")} == ALL - {"opaque", "single", "member", "rule"}
    [rule] = [r for a, r in rows.items() if a.startswith("?")]
    assert rule["type"] == "fake:Rule" and rule["pid"] == lost["rule"]["data"]["pid"] and rule["how"] == "parent"
    assert report["coverage"]["fake:Rule"]["unknown_address"] == 1


def test_rb06_exclusive_children_through_the_parent(rb, control):
    assert_done(rb.run("all_types.py"))
    lost = rb.lose_state()
    seq = control.control("calls")[-1]["seq"]
    report = rb.rebuild("all_types.py")
    rows = _rows(report)
    assert rows["rule"]["how"] == "parent" and rows["rule"]["pid"] == lost["rule"]["data"]["pid"]
    children = [c for c in control.control("calls", since=seq)
                if c["op"] == "list" and c["type"] == "fake:Rule"]
    assert children  # read through the parent's collection (no owner list for tagless rules)
    assert "buldoz:address" not in tags_of({"properties": rb.state()["rule"]["data"]["observed"]})


# --------------------------------------------------------------------------- RB-02


def test_rb02_plan_after_rebuild_only_unverified_write_only(rb):
    assert_done(rb.run("all_types.py"))
    rb.lose_state()
    assert rb.rebuild("all_types.py")["status"] == "rebuilt"
    plan = rb.plan("all_types.py")
    by = {a["address"]: a for a in plan["actions"]}
    # opaque (state_only) is not recoverable: the program creates it again
    assert by.pop("opaque")["kind"] == "create"
    secret = by.pop("secret")
    assert secret["kind"] == "update"
    assert {(tuple(e["path"]), e["class"]) for e in secret["diff"]} == {(("Password",), "unverified")}
    assert by == {}, {a: (x["kind"], x.get("diff")) for a, x in by.items()}
    assert plan["summary"]["strict_findings"] == []


# --------------------------------------------------------------------------- RB-03


def test_rb03_two_objects_one_address_conflict(rb, control):
    assert_done(rb.run("all_types.py"))
    lost = rb.lose_state()
    original = next(o for o in control.control("objects") if o["pid"] == lost["tagged"]["data"]["pid"])
    control.control("create", instance=INSTANCE, type="fake:Tagged",
                    properties={"Name": "impostor", "Size": 1, "Tags": original["properties"]["Tags"]})
    report = rb.rebuild("all_types.py")
    [conflict] = report["conflicts"]
    assert conflict["address"] == "tagged" and len(conflict["pids"]) == 2
    assert lost["tagged"]["data"]["pid"] in conflict["pids"]
    assert "tagged" not in rb.state() and "tagged" not in _rows(report)
    assert report["coverage"]["fake:Tagged"]["conflicts"] == 1


# --------------------------------------------------------------------------- RB-04


def test_rb04_vanished_rows_kept_unless_prune(rb, control):
    assert_done(rb.run("all_types.py"))
    pid = rb.state()["slow"]["data"]["pid"]
    control.control("delete", pid=pid)
    report = rb.rebuild("all_types.py")
    assert report["vanished"] == [{"address": "slow", "type": "fake:Slow", "pid": pid, "pruned": False}]
    assert rb.state()["slow"]["data"]["status"] == "live"
    # rows already tracked are left untouched (still applied, not unverified)
    assert not rb.state()["tagged"]["data"].get("applied_unknown")
    assert {k["address"] for k in report["kept"]} >= ALL - {"slow"}

    pruned = rb.rebuild("all_types.py", prune=True)
    assert pruned["vanished"] == [{"address": "slow", "type": "fake:Slow", "pid": pid, "pruned": True}]
    gone = rb.state(include_gone=True)["slow"]["data"]
    assert gone["status"] == "gone" and gone["tombstone"]["reason"] == "vanished"


def _apply_before_the_lease(monkeypatch, store_path, change):
    """Run ``change(store)`` (another process's apply) after rebuild decided
    what to write but before it takes its lease."""
    from buldoz_store.sqlite import SQLiteStore

    real = SQLiteStore.acquire
    done = []

    def acquire(self, stack, *args, **kwargs):
        if not done:
            done.append(1)
            other = SQLiteStore.open(store_path)
            try:
                change(other)
            finally:
                other.close()
        return real(self, stack, *args, **kwargs)

    monkeypatch.setattr(SQLiteStore, "acquire", acquire)
    return done


def test_rb04_rebuild_never_overwrites_a_row_changed_since_it_decided(rb, control, monkeypatch):
    """03 § Rebuild: rows are read and the cloud searched without the lease;
    the writes then CAS on the versions decided from. An apply that wrote a
    row in between keeps its row; rebuild reports a conflict."""
    assert_done(rb.run("all_types.py"))
    pid = rb.state()["slow"]["data"]["pid"]
    control.control("delete", pid=pid)
    rows = rb.lose_rows("tagged")  # lost: rebuild will write it from the cloud

    def concurrent_apply(store):
        slow = store.get_resource(STACK, "slow")  # re-created by the apply: not vanished
        store.raw_put_resource(STACK, "slow", {**slow.data, "pid": "fake/recreated"})
        store.raw_put_resource(STACK, "tagged", {**rows["tagged"]["data"], "applied_inputs": {"by": "apply"}})

    done = _apply_before_the_lease(monkeypatch, rb.store_path, concurrent_apply)
    report = rb.rebuild("all_types.py", prune=True)
    assert done
    changed = {c["address"] for c in report["conflicts"] if c.get("reason") == "changed during rebuild"}
    assert changed == {"slow", "tagged"}
    state = rb.state()
    assert state["slow"]["data"]["status"] == "live" and state["slow"]["data"]["pid"] == "fake/recreated"
    assert state["tagged"]["data"]["applied_inputs"] == {"by": "apply"}
    assert "tagged" not in _rows(report)


# --------------------------------------------------------------------------- RB-05


def test_rb05_other_store_and_other_stack_ignored(rb, tmp_path, control):
    other_store = str(tmp_path / "other.db")
    assert_done(rb.run("digest.py"))
    assert_done(rb.run("digest.py", store_path=other_store))  # another installation, same cloud
    assert_done(rb.run("digest.py", stack="other"))  # another stack, same store
    assert len(control.control("objects", type="fake:Tagged")) == 9  # same addresses three times
    lost = rb.lose_state()
    report = rb.rebuild("digest.py")
    assert not report["conflicts"], report["conflicts"]
    assert {a: r["pid"] for a, r in _rows(report).items()} == {a: r["data"]["pid"] for a, r in lost.items()}
    other = rb.rebuild(None, backends=rb.backends(lost), stack="other")
    assert len(other["rows"]) == 3
    assert not {r["pid"] for r in other["rows"]} & {r["data"]["pid"] for r in lost.values()}


# --------------------------------------------------------------------------- RB-07


def test_rb07_digest_addresses(rb, control):
    control.control("profile", instance=INSTANCE, name="gcp")
    assert_done(rb.run("digest.py"))
    lost = rb.lose_state()
    markers = {r["data"]["pid"]: a for a, r in lost.items()}

    with_ir = rb.rebuild("digest.py")
    assert {a: r["pid"] for a, r in _rows(with_ir).items()} == {a: r["data"]["pid"] for a, r in lost.items()}
    assert {r["how"] for r in with_ir["rows"]} == {"ir"}

    rb.lose_state()
    without = rb.rebuild(None, backends=rb.backends(lost))
    rows = _rows(without)
    assert rows["plain"]["how"] == "marker"  # short lowercase: verbatim on gcp too
    unknown = {a: r for a, r in rows.items() if a.startswith("?")}
    assert {markers[r["pid"]] for r in unknown.values()} == {"region:eu-west-3/bucket", "Upper"}
    assert all(r["how"] == "unknown" and len(a) == 55 for a, r in unknown.items())
    assert without["coverage"]["fake:Tagged"]["unknown_address"] == 2

    # an object removed from the IR: rebuilt as owned, address unknown; the plan deletes it
    rb.lose_state()
    dropped = rb.rebuild("digest.py", drop="1")
    assert {a for a in _rows(dropped) if a.startswith("?")} == set(unknown)
    plan = rb.plan("digest.py", drop="1")
    assert kinds(plan) == {a: "delete" for a in unknown}
    assert_done(rb.run("digest.py", drop="1"))
    remaining = {o["pid"] for o in control.control("objects", type="fake:Tagged")}
    assert remaining == {lost["plain"]["data"]["pid"]}
    assert rb.plan("digest.py", drop="1")["actions"] == []


# --------------------------------------------------------------------------- RB-08


@pytest.fixture
def rb_field(tmp_path, fake_cloud, control) -> Rebuild:
    """A test bundle where fake:TaggedLate declares `address_field: [Description]`."""
    entries = []
    bundle = adapter.open_bundle(str(REGISTRY))
    for type_name in bundle.types():
        entry = bundle.entry(type_name)
        if type_name == "fake:TaggedLate":
            entry["ownership"]["address_field"] = ["Description"]
        entries.append(entry)
    out = tmp_path / "registry"
    adapter.build_bundle(str(out), bundle.ns, bundle.version + "-rb08", entries)
    for side in ("normalizers", "provenance.json"):
        src = REGISTRY / side
        if src.is_dir() and not (out / side).exists():
            shutil.copytree(src, out / side)
    return Rebuild(tmp_path, fake_cloud, control, registry=out)


def test_rb08_address_field_restores_the_address(rb_field, control):
    control.control("profile", instance=INSTANCE, name="gcp")
    assert_done(rb_field.run("address_field.py"))
    lost = rb_field.lose_state()
    objects = {o["pid"]: o for o in control.control("objects", type="fake:TaggedLate")}
    upper = objects[lost["Late-Upper"]["data"]["pid"]]
    assert upper["properties"]["Description"] == "Late-Upper"  # the engine wrote it: digested marker
    assert tags_of(upper)["buldoz-address"].startswith("h-")
    assert objects[lost["late-plain"]["data"]["pid"]]["properties"].get("Description") is None  # verbatim

    report = rb_field.rebuild(None, backends=rb_field.backends(lost))
    rows = _rows(report)
    assert rows["Late-Upper"]["how"] == "address_field"
    assert rows["late-plain"]["how"] == "marker"
    assert rb_field.plan("address_field.py")["actions"] == []


# --------------------------------------------------------------------------- RB-14


def _drop_address_marker(control, pid: str) -> None:
    """Remove the object's `buldoz:address` tag out of band (store and stack markers stay)."""
    [obj] = [o for o in control.control("objects") if o["pid"] == pid]
    control.control("mutate", pid=pid, patch={"Tags": [t for t in obj["properties"]["Tags"]
                                                         if t["Key"] != "buldoz:address"]})


def test_rb14_objects_without_their_address_marker(rb, control):
    """An object whose address marker was removed out of band (M4 night of 12-17:
    a VPC kept its store and stack tags, no sweep could delete it) is still
    ours: never silently dropped. A natural-key lookup (IR) puts it back at
    its address; else it is rebuilt `owned, address unknown`, which the plan
    deletes."""
    assert_done(rb.run("all_types.py"))
    for address in ("tagged", "comp"):  # provider-assigned identity; natural key (Name)
        _drop_address_marker(control, rb.state()[address]["data"]["pid"])
    lost = rb.lose_state()

    with_ir = rb.rebuild("all_types.py")
    rows = _rows(with_ir)
    assert rows["comp"]["how"] == "natural_key" and rows["comp"]["pid"] == lost["comp"]["data"]["pid"]
    [unknown] = [a for a in rows if a.startswith("?")]
    assert rows[unknown]["pid"] == lost["tagged"]["data"]["pid"] and rows[unknown]["how"] == "unknown"
    assert len(unknown) == 55 and "tagged" not in rows
    assert with_ir["coverage"]["fake:Tagged"]["unknown_address"] == 1
    plan = rb.plan("all_types.py")
    assert kinds(plan)[unknown] == "delete" and kinds(plan)["tagged"] == "create"

    rb.lose_state()
    without = rb.rebuild(None, backends=rb.backends(lost))
    unknown_pids = {r["pid"] for a, r in _rows(without).items() if a.startswith("?") and r["how"] == "unknown"}
    assert unknown_pids == {lost["tagged"]["data"]["pid"], lost["comp"]["data"]["pid"]}


def test_rb14_destroyed_after_a_rebuild_without_the_ir(rb, control):
    """The nightly sweep's case: rebuild without the IR, then a program declaring
    nothing of it deletes the unaddressed object with the others."""
    assert_done(rb.run("digest.py"))
    pid = rb.state()["Upper"]["data"]["pid"]
    _drop_address_marker(control, pid)
    lost = rb.lose_state()
    report = rb.rebuild(None, backends=rb.backends(lost))
    [unknown] = [a for a, r in _rows(report).items() if r["pid"] == pid]
    assert unknown.startswith("?") and _rows(report)[unknown]["how"] == "unknown"
    assert kinds(rb.plan("digest.py", drop="1"))[unknown] == "delete"
    assert_done(rb.run("digest.py", drop="1"))
    assert pid not in {o["pid"] for o in control.control("objects")}
    assert set(rb.state()) == {"plain"}


# --------------------------------------------------------------------------- RB-15


@pytest.mark.parametrize("lookups_lag", [False, True])
def test_rb15_a_lagging_owner_list_and_a_lookup_by_key(rb, control, lookups_lag):
    """buldoz-aws night of 12-17: SQS ListQueues missed new queues for about a
    minute, so a rebuild right after the tests listed none of them, while
    GetQueueUrl (the lookup by name) found them at once. With the IR, rebuild
    looks a natural-key object up by its key when the owner listing missed it:
    found when the lookup does not lag; a lookup that lags too misses it."""
    control.control("list_lag", type="fake:Composite", lists=50, lookups=lookups_lag)
    assert_done(rb.run("all_types.py"))
    lost = rb.lose_state()
    rows = _rows(rb.rebuild("all_types.py"))
    if lookups_lag:
        assert "comp" not in rows
    else:
        assert rows["comp"]["how"] == "natural_key" and rows["comp"]["pid"] == lost["comp"]["data"]["pid"]


# --------------------------------------------------------------------------- MV-21 (part: rebuild side)


def test_mv21_rebuild_recreates_moved_tombstones(rb):
    """A row of another stack whose `aliases` name this stack's address (14 §
    Rebuild): rebuilding this stack recreates the `moved` tombstone that keeps
    the source program from recreating the object. (Cross-stack moves
    themselves are step 15: the alias is seeded here.)"""
    assert_done(rb.run("digest.py", stack="other"))
    adapter.patch_row(rb.store_path, "other", "plain", {"aliases": [f"{STACK}//plain"]})
    report = rb.rebuild("digest.py")
    assert report["moved"] == [{"address": "plain", "to": {"stack": "other", "address": "plain"}}]
    tomb = rb.state(include_gone=True)["plain"]["data"]
    assert tomb["status"] == "gone" and tomb["tombstone"]["reason"] == "moved"
    assert tomb["tombstone"]["to"] == {"stack": "other", "address": "plain"}
    # the source program still declaring it: the plan refuses (14 § After the move)
    with pytest.raises(Exception, match="plan.moved_away"):
        rb.plan("digest.py")


# --------------------------------------------------------------------------- the engine process


def test_rebuild_command_exit_codes(rb, tmp_path):
    assert_done(rb.run("digest.py"))
    job = {"program": str(rb.program_dir / "digest.py"), "stack": STACK, "store": rb.store_path,
           "providers": rb.providers, "registries": {"fake": str(rb.registry)},
           "config": {"fake:region": INSTANCE["region"], "fake:account": INSTANCE["account"]}, "dry_run": True}
    code, out, err = adapter.engine_command("rebuild", job, str(tmp_path / "rebuild.job.json"))
    assert code == 0, err
    assert out["status"] == "dry_run" and len(out["kept"]) == 3
    code, out, err = adapter.engine_command("rebuild", {**job, "program": None, "dry_run": False},
                                            str(tmp_path / "rebuild2.job.json"))
    assert code == 1 and out["status"] == "refused", (out, err)


# --------------------------------------------------------------------------- EN-54


def test_en54_rebuild_refuses_a_provider_serving_other_entries(rb, tmp_path):
    """A rebuild may read every type of its bundles: one the provider serves
    from another entry (05 § describe; this harness sets the fake's bundle
    explicitly, which wins over the engine's) refuses it before any call."""
    from engine.conftest import project_registry, timeouts_overlay

    assert_done(rb.run("all_types.py"))
    lost = rb.lose_state()
    since = len(rb.control.control("calls"))
    rb.registry = project_registry(tmp_path, "en54-rebuild", [timeouts_overlay("fake:Slow")])
    report = rb.rebuild(None, backends=rb.backends(lost))
    assert report["status"] == "refused" and "for fake:Slow" in report["message"], report
    assert len(rb.control.control("calls")) == since
