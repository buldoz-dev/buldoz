"""RV-01…RV-10 (07 § D, step 14b): values from other stacks."""

from __future__ import annotations

import json

import pytest

from .conftest import APP, NET, PASSWORD, SSM


def _addresses(result) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def _obj(rv, type_name: str, owner: str) -> dict:
    (obj,) = [o for o in rv.objects(type_name) if o["all_properties"].get("Owner") == owner]
    return obj


def _password(rv, owner: str) -> str:
    return _obj(rv, "fake:Secretive", owner)["write_only"]["Password"]


def _single(rv, name: str) -> dict:
    (obj,) = [o for o in rv.objects("fake:Single") if o["all_properties"].get("Name") == name]
    return obj["all_properties"]


def _vpc(rv) -> dict:
    (obj,) = [o for o in rv.objects("fake:Tagged") if o["all_properties"].get("Name") == "rv-vpc"]
    return obj["all_properties"]


# --------------------------------------------------------------------------- RV-01


def test_rv01_exports_are_definitions_and_consumers_read_current_values(rv):
    assert rv.net()["status"] == "finished"
    exports, version = rv.exports(NET)
    assert version is not None
    assert exports["vpc_id"]["definition"] == {"$t": "ref", "address": "vpc", "path": ["Id"]}
    assert exports["db_password"]["sensitive"] is True and exports["db_secret"]["sensitive"] is True
    assert exports["vpc_id"]["sensitive"] is False
    # no value anywhere: the provider-assigned Id is not in the export set
    assert _vpc(rv)["Id"] not in json.dumps(exports)
    r = rv.app(reads="vpc_id,size,name,label,res")
    assert r["status"] == "finished", r["message"]
    vpc = _vpc(rv)
    assert _single(rv, "rv-a-id")["Value"] == vpc["Id"]
    assert _single(rv, "rv-a-res")["Value"] == vpc["Id"]
    assert _single(rv, "rv-a-size")["Value"] == "1"
    assert _single(rv, "rv-a-name")["Value"] == "vpc-rv-vpc"
    assert _single(rv, "rv-a-label")["Value"] == "n-1"
    assert {(r_["stack"], r_.get("export") or r_.get("address")) for r_ in r["ir_stack_reads"]} == {
        (NET, "vpc_id"), (NET, "size"), (NET, "vpc_name"), (NET, "size_label"), (NET, "vpc")}
    assert rv.app(reads="vpc_id,size,name,label,res", plan_only=True)["actions"] == []


# --------------------------------------------------------------------------- RV-02


def test_rv02_producer_change_flows_without_lock_change(rv):
    rv.net()
    assert rv.app(reads="size,label")["status"] == "finished"
    lock = rv.tmp / f"{APP}.lock"
    before_lock = lock.read_bytes() if lock.exists() else None
    before = rv.app(reads="size,label", plan_only=True)
    assert before["actions"] == []
    assert rv.net(size=2)["status"] == "finished"
    after = rv.app(reads="size,label", plan_only=True)
    assert _addresses(after) == {"a-size": "update", "a-label": "update"}
    assert after["ir_hash"] != before["ir_hash"]
    assert (lock.read_bytes() if lock.exists() else None) == before_lock  # not lock-backed (16)
    assert rv.app(reads="size,label")["status"] == "finished"
    assert _single(rv, "rv-a-label")["Value"] == "n-2"


# --------------------------------------------------------------------------- RV-03


def test_rv03_producer_apply_between_plan_and_apply_is_stale(rv):
    rv.net()
    rv.app(reads="vpc_id")
    path, planned = rv.plan_file(APP, reads="vpc_id,size")
    pre = json.loads(path.read_text())["preconditions"]
    assert "vpc" in pre["foreign_rows"][NET] and NET in pre["foreign_exports"]
    assert rv.net(size=3)["status"] == "finished"  # the producer's row changes
    since = rv.last_call()
    code, out, err = rv.apply_file(path)
    assert (code, out["status"]) == (4, "stale"), (out, err[-2000:])
    assert {(c["kind"], c.get("stack")) for c in out["execution"]["changed"]} >= {("foreign_row", NET)}
    assert rv.mutations(since) == []
    # an export-set change alone also stales it
    path, _ = rv.plan_file(APP, reads="vpc_id,size")
    assert rv.net(size=3, drop="size_label")["status"] == "finished"
    code, out, _ = rv.apply_file(path)
    assert (code, out["status"]) == (4, "stale")
    assert any(c["kind"] == "foreign_exports" for c in out["execution"]["changed"])


def test_rv03_an_older_plan_never_undoes_a_newer_export_change(rv):
    """The stack's own export set: an exports-only plan (`size_label` n- → b-)
    applied after a newer apply (n- → c-) is stale, not applied on top."""
    rv.net()
    path, _ = rv.plan_file(NET, label_prefix="b-")
    exports = json.loads(path.read_text())["exports"]
    assert [(c["name"], c["change"]) for c in exports] == [("size_label", "changed")]
    assert rv.net(label_prefix="c-")["status"] == "finished"
    code, out, err = rv.apply_file(path)
    assert (code, out["status"]) == (4, "stale"), (out, err[-2000:])
    assert [(c["kind"], c.get("name")) for c in out["execution"]["changed"]] == [("export", "size_label")]
    assert "'c-'" in json.dumps(rv.exports(NET)[0]["size_label"]["definition"])


# --------------------------------------------------------------------------- RV-04


def test_rv04_missing_stack_export_row_or_attribute(rv):
    from backend.conftest import REGISTRY

    from buldoz_core.registry import Bundle
    from buldoz_engine.remote import StackReader
    from buldoz_engine.resolver import ResolveFailed

    with pytest.raises(Exception, match="stack net has no export vpc_id"):
        rv.app(reads="vpc_id")  # the producer was never applied
    rv.net()
    with pytest.raises(Exception, match="stack net has no export nope"):
        rv.app(reads="missing")
    with pytest.raises(Exception, match=r"net/ghost does not exist"):
        rv.app(reads="ghost")
    store = rv.store()
    try:
        reader = StackReader(None, store=store, stack=APP, bundles={"fake": Bundle.open(str(REGISTRY))})
        with pytest.raises(ResolveFailed, match=r"bdz refresh -s net"):
            reader.stack_read({"stack": NET, "address": "vpc", "path": ["Nope"]})
        with pytest.raises(ResolveFailed, match="is this stack"):
            reader.stack_read({"stack": APP, "export": "x"})
        rows = {r.address: r for r in store.list_resources(NET)}
        data = dict(rows["vpc"].data, status="creating")
        store.raw_put_resource(NET, "vpc", data)
        with pytest.raises(ResolveFailed, match="net/vpc is creating"):
            reader.stack_read({"stack": NET, "export": "vpc_id"})
    finally:
        store.close()


# --------------------------------------------------------------------------- RV-05


def test_rv05_moved_row_is_followed_with_a_warning(rv):
    rv.net()
    rv.app(reads="res")
    vpc_id = _vpc(rv)["Id"]
    assert rv.net(vpc_addr="vpc2")["status"] == "finished"  # moved inside net (alias)
    assert rv.state(NET)["vpc"]["data"]["tombstone"]["reason"] == "moved"
    r = rv.app(reads="res", plan_only=True)
    assert r["actions"] == []
    assert any("update the reference to net/vpc2" in w["message"] for w in r["summary"]["warnings"])
    assert {"vpc", "vpc2"} <= set(r["preconditions"]["foreign_rows"][NET])
    assert _single(rv, "rv-a-res")["Value"] == vpc_id


# --------------------------------------------------------------------------- RV-06


def test_rv06_sensitive_values_are_handles(rv):
    rv.net()
    r = rv.app(reads="pw,gen")
    assert r["status"] == "finished", r["message"]
    generated = _obj(rv, "fake:Secretive", "owner-net")["all_properties"]["Secret"]
    assert _password(rv, "owner-a-pw") == PASSWORD
    assert _password(rv, "owner-a-gen") == generated
    # the consumer's rows and plan hold handles and HMACs, never the values
    blob = json.dumps(rv.state(APP)) + json.dumps(r)
    assert PASSWORD not in blob and generated not in blob
    hm = rv.state(APP)["a-pw"]["data"]["applied_inputs"]["Password"]
    assert hm["$t"] == "hmac" and hm["ref"] == "buldoz-export:net/db_password"
    assert rv.app(reads="pw,gen", plan_only=True)["actions"] == []


def test_rv06_generated_secret_needs_decrypt_rights_on_the_producer_key(rv_kms):
    rv = rv_kms
    assert rv.net()["status"] == "finished"
    assert rv.app(reads="pw")["status"] == "finished"
    rv.control.control("kms_restrict", principal="ambient", stacks=[APP, "*"])
    since = rv.last_call()
    r = rv.app(reads="pw,gen")
    assert r["status"] == "refused"
    assert "decrypt rights" in r["message"] and "stack net" in r["message"]
    assert rv.mutations(since) == []
    # the given secret still resolves through its ref with the consumer's credentials
    assert rv.app(reads="pw", plan_only=True)["actions"] == []


# --------------------------------------------------------------------------- RV-07


def test_rv07_readers_warn_the_producer_and_fail_strict(rv):
    rv.net()
    rv.app(reads="vpc_id,res")
    readers = rv.readers(NET)
    assert {e["target"] for e in readers[APP]} == {"export:vpc_id", "address:vpc"}
    assert all(set(e) == {"target", "run", "at"} for e in readers[APP])  # pointers only
    r = rv.run(NET, plan_only=True, drop="vpc_id")
    kinds = {(f["kind"], f.get("export") or f.get("address")) for f in r["summary"]["strict_findings"]}
    assert ("reader_break", "vpc_id") in kinds
    s = rv.run(NET, plan_only=True, strict=True, drop="vpc_id")
    assert s["status"] == "strict"
    d = rv.run(NET, plan_only=True, with_vpc="0")
    assert ("reader_break", "vpc") in {(f["kind"], f.get("address")) for f in d["summary"]["strict_findings"]}
    assert rv.run(NET, plan_only=True, strict=True, with_vpc="0")["status"] == "strict"
    # a change nobody reads is not a finding
    assert rv.run(NET, plan_only=True, strict=True, drop="size_label")["status"] == "planned"


# --------------------------------------------------------------------------- RV-08


def test_rv08_readers_follow_the_consumer_and_prune(rv):
    from buldoz_engine.remote import prune_readers, readers_of

    rv.net()
    rv.app(reads="vpc_id,size")
    assert {e["target"] for e in rv.readers(NET)[APP]} == {"export:vpc_id", "export:size"}
    assert rv.app(reads="size")["status"] == "finished"
    assert {e["target"] for e in rv.readers(NET)[APP]} == {"export:size"}
    r = rv.app(reads="")  # reads nothing now: entries removed
    assert r["status"] == "finished"
    assert APP not in rv.readers(NET)
    store = rv.store()
    try:
        store.put_readers(NET, "ghost", [{"target": "export:size", "run": "r", "at": "2026-12-13T00:00:00Z"}])
        assert [x["consumer"] for x in readers_of(store, NET)] == ["ghost"]
        assert prune_readers(store, NET) == ["ghost"]
        assert store.list_readers(NET) == {}
    finally:
        store.close()


def test_rv08_bookkeeping_runs_without_actions(rv):
    """A consumer whose reads change but whose resources do not still records
    its readers entries (the executor runs for the bookkeeping)."""
    rv.net()
    rv.app(reads="vpc_id")
    store = rv.store()
    try:
        store.put_readers(NET, APP, [])
    finally:
        store.close()
    assert APP not in rv.readers(NET)
    r = rv.app(reads="vpc_id")
    assert r["actions"] == [] and r["status"] == "finished"
    assert {e["target"] for e in rv.readers(NET)[APP]} == {"export:vpc_id"}


# --------------------------------------------------------------------------- RV-09


def test_rv09_observed_for_provider_assigned_applied_otherwise(rv):
    from backend.conftest import REGISTRY

    from buldoz_core.registry import Bundle
    from buldoz_engine.remote import StackReader, output_values

    rv.net()
    store = rv.store()
    try:
        row = store.get_resource(NET, "vpc")
        data = json.loads(json.dumps(row.data))
        data["observed"]["Size"] = 9            # drift on an input: the export keeps the applied value
        data["observed"]["Id"] = "vpc-observed"  # a provider-assigned attribute: read from observed
        data["applied_inputs"]["Id"] = "vpc-applied"
        store.raw_put_resource(NET, "vpc", data)
        bundles = {"fake": Bundle.open(str(REGISTRY))}
        reader = StackReader(None, store=store, stack=APP, bundles=bundles)
        assert reader.stack_read({"stack": NET, "export": "size"}) == {"value": 1}
        assert reader.stack_read({"stack": NET, "export": "vpc_id"}) == {"value": "vpc-observed"}
        assert reader.stack_read({"stack": NET, "export": "size_label"}) == {"value": "n-1"}
        assert reader.stack_read({"stack": NET, "export": "vpc_name"}) == {"value": "vpc-rv-vpc"}
        assert reader.stack_read({"stack": NET, "export": "db_secret"}) == {
            "handle": {"$t": "secret", "ref": "buldoz-export:net/db_secret"}}
        whole = reader.stack_read({"stack": NET, "address": "db", "path": []})["value"]
        assert whole["Secret"] == {"$t": "secret", "ref": 'buldoz:net/db#["Secret"]'}
        assert whole["Password"]["$t"] == "secret"
        shown = output_values(store, NET, bundles=bundles, store_id=store.meta()[0]["store_id"])
        assert shown["db_password"] == "(sensitive)" and shown["size"] == 1
    finally:
        store.close()


# --------------------------------------------------------------------------- RV-10


def test_rv10_publishing_through_a_secret_store(rv):
    """16 § C: the producer publishes into the cloud (a sink); the consumer
    reads it with a plain secret ref, no Buldoz link between the stacks."""
    assert rv.net(with_pub="1")["status"] == "finished"
    published = rv.control.control("objects", type="fake:Secretive")
    plain = next(o for o in published if o["all_properties"].get("Owner") == "owner-pub")["all_properties"]["Secret"]
    r = rv.app(reads="ssm")
    assert r["status"] == "finished", r["message"]
    assert _password(rv, "owner-a-ssm") == plain
    assert rv.readers(NET) == {}  # not a Buldoz read
    assert rv.state(APP)["a-ssm"]["data"]["applied_inputs"]["Password"]["ref"] == SSM


def test_rv06_sensitive_literal_export_is_refused(tmp_path):
    """An export is stored as a definition: a sensitive literal would be stored in clear."""
    from buldoz import testing
    from buldoz._program import BuldozError

    prog = tmp_path / "main.py"
    prog.write_text("from buldoz import Output, export\nexport('token', Output.secret('t0ps3cret-value'))\n")
    with pytest.raises(BuldozError, match="sensitive literal"):
        testing.synth(prog)
    prog.write_text("from buldoz import export, secret_ref\nexport('token', secret_ref('env:TOKEN'))\n")
    assert testing.synth(prog)["outputs"]["token"] == {"$t": "secret", "ref": "env:TOKEN"}


# --------------------------------------------------------------------------- FN5


def test_function_calls_in_exports_are_evaluated_for_the_reader(rv):
    """20 (FN5): an export definition may hold function calls; a reader gets
    their results — provider functions through the reader's run's provider,
    at plan and at synth (``apply`` on the read value) alike."""
    import hashlib

    assert rv.net(with_fn=1)["status"] == "finished"
    exports, _ = rv.exports(NET)
    assert exports["joined"]["definition"]["$t"] == "fn" and exports["joined"]["definition"]["fn"] == "fake::concat"
    assert exports["digest"]["definition"]["fn"] == "buldoz::sha256@1"
    r = rv.app(reads="fn")
    assert r["status"] == "finished", r["message"]
    assert _single(rv, "rv-a-joined")["Value"] == "net-rv-vpc"
    assert _single(rv, "rv-a-joined-synth")["Value"] == "NET-RV-VPC"
    assert _single(rv, "rv-a-digest")["Value"] == hashlib.sha256(b"rv-vpc").hexdigest()
