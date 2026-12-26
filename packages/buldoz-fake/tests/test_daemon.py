"""The fake cloud, exercised through a real daemon subprocess."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from buldoz_fake.client import CloudError, ConnectionDropped, FakeCloudClient

REGISTRY = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0" / "fake-registry"
PARIS = {"partition": "fake", "account": "111111111111", "region": "eu-west-3"}
OHIO = {"partition": "fake", "account": "111111111111", "region": "us-east-2"}
MARKERS = [{"Key": "buldoz:managed-by", "Value": "store1"}, {"Key": "buldoz:stack", "Value": "demo"},
           {"Key": "buldoz:address", "Value": "net/vpc"}]


@pytest.fixture
def daemon():
    # AF_UNIX paths are limited to ~108 bytes: a fresh short directory per test.
    sock_dir = Path(tempfile.mkdtemp(prefix="tf-", dir="/tmp"))
    sock = sock_dir / "cloud.sock"
    # the daemon's own defaults: not the extension-off run's switch (step 17), which is for the engine suites
    env = {k: v for k, v in os.environ.items() if k != "BULDOZ_FAKE_EXTENSION"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "buldoz_fake.daemon", "--socket", str(sock), "--registry", str(REGISTRY)],
        stderr=subprocess.PIPE, env=env,
    )
    deadline = time.monotonic() + 10
    while True:  # ready = accepts a connection
        assert proc.poll() is None, proc.stderr.read().decode()
        assert time.monotonic() < deadline, "daemon did not start"
        try:
            FakeCloudClient(str(sock), timeout=5).close()
            break
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(0.02)
    clients: list[FakeCloudClient] = []

    def connect() -> FakeCloudClient:
        client = FakeCloudClient(str(sock))
        clients.append(client)
        return client

    yield connect
    for client in clients:
        client.close()
    proc.terminate()
    proc.wait(timeout=10)
    shutil.rmtree(sock_dir, ignore_errors=True)


@pytest.fixture
def c(daemon) -> FakeCloudClient:
    return daemon()


def error_of(fn, *args, **kwargs) -> CloudError:
    with pytest.raises(CloudError) as info:
        fn(*args, **kwargs)
    return info.value


def create(c, type_, props, **kw):
    return c.cloud("create", instance=PARIS, type=type_, properties=props, **kw)


# --------------------------------------------------------------------------- identity


def test_provider_assigned_identity_computed_attributes_and_defaults(c):
    done = create(c, "fake:Tagged", {"Name": "web", "Tags": MARKERS})["done"]
    ident = done["identifier"]["Id"]
    assert ident.startswith("tagged-")
    assert done["pid"] == f'fake/fake/111111111111/eu-west-3/fake:Tagged/{{"Id":"{ident}"}}'
    props = done["properties"]
    assert props["Arn"] == f"arn:fake:fake:eu-west-3:111111111111:tagged/{ident}"
    assert props["Endpoint"].startswith(ident) and props["Mode"] == "safe" and props["Size"] == 1
    assert done["etag"] == '"1"' and done["created_at"] > 0
    assert c.cloud("read", instance=PARIS, type="fake:Tagged", identifier={"Id": ident})["properties"] == props


def test_read_only_given_is_invalid(c):
    assert error_of(create, c, "fake:Tagged", {"Name": "x", "Id": "mine"}).code == "ReadOnlyProperty"


def test_schema_validation(c):
    assert error_of(create, c, "fake:Tagged", {"Name": "Bad_Name"}).error_class == "Invalid"
    assert error_of(create, c, "fake:Tagged", {"Name": "ok", "Size": 1000}).error_class == "Invalid"


def test_natural_key_and_derived_identity(c):
    done = create(c, "fake:Named", {"Name": "role-a", "Target": "t"})["done"]
    assert done["identifier"] == {"Name": "role-a"}
    assert done["properties"]["Arn"] == "arn:fake:fake::111111111111:named/role-a"  # the registry's derive
    assert error_of(create, c, "fake:Named", {"Name": "role-a", "Target": "t"}).error_class == "AlreadyExists"
    # global location: another region of the same account is the same namespace
    err = error_of(c.cloud, "create", instance=OHIO, type="fake:Named", properties={"Name": "role-a", "Target": "t"})
    assert err.error_class == "AlreadyExists"


def test_client_token_idempotency(c):
    a = create(c, "fake:Tagged", {"Name": "web"}, client_token="tok-1")["done"]
    b = create(c, "fake:Tagged", {"Name": "web"}, client_token="tok-1")["done"]
    assert a["identifier"] == b["identifier"]
    assert len(c.control("objects", type="fake:Tagged")) == 1
    assert error_of(create, c, "fake:Tagged", {"Name": "other"}, client_token="tok-1").code == "IdempotentParameterMismatch"
    # idempotency "none": the same token creates twice (a non-idempotent create)
    create(c, "fake:TaggedLate", {"Description": "x"}, client_token="tok-2")
    create(c, "fake:TaggedLate", {"Description": "x"}, client_token="tok-2")
    assert len(c.control("objects", type="fake:TaggedLate")) == 2


# --------------------------------------------------------------------------- updates


def test_create_only_and_provider_computed(c):
    done = create(c, "fake:Tagged", {"Name": "web"})["done"]
    ident = done["identifier"]
    err = error_of(c.cloud, "update", instance=PARIS, type="fake:Tagged", identifier=ident, properties={"Name": "x"})
    assert err.code == "CreateOnlyProperty"
    after = c.cloud("update", instance=PARIS, type="fake:Tagged", identifier=ident, properties={"Size": 3})["done"]
    assert after["properties"]["Size"] == 3 and after["etag"] == '"2"'
    assert after["properties"]["Endpoint"] != done["properties"]["Endpoint"]  # provider-computed changes on update


def test_update_takes_the_applied_inputs_and_replaces_each_property_whole(c):
    """``applied`` (05 § apply, Nested members): the prior applied inputs a
    provider passes on; the fake needs none of it — a nested member the update
    leaves out is removed, whatever ``applied`` holds."""
    ident = create(c, "fake:Named", {"Name": "role", "Target": "t", "Policy": {"a": 1, "b": 2}})["done"]["identifier"]
    after = c.cloud("update", instance=PARIS, type="fake:Named", identifier=ident, properties={"Policy": {"a": 1}},
                    applied={"Name": "role", "Target": "t", "Policy": {"a": 1, "b": {"$t": "hmac", "k": "k1", "v": "0"}}})
    assert after["done"]["properties"]["Policy"] == {"a": 1}


def test_etag_precondition(c):
    ident = create(c, "fake:Tagged", {"Name": "web"})["done"]["identifier"]
    err = error_of(c.cloud, "update", instance=PARIS, type="fake:Tagged", identifier=ident,
                   properties={"Size": 2}, etag='"7"')
    assert err.error_class == "PreconditionFailed"


def test_generated_secret_once_and_write_only_hidden(c):
    done = create(c, "fake:Secretive", {"Owner": "ci", "Password": "s3cr3t-pass", "Tags": MARKERS})["done"]
    secret = done["generated"]["Secret"]
    assert secret.startswith("fks-")
    view = c.cloud("read", instance=PARIS, type="fake:Secretive", identifier=done["identifier"])
    assert "Secret" not in view["properties"] and "Password" not in view["properties"]
    [obj] = c.control("objects", type="fake:Secretive")
    assert obj["write_only"] == {"Password": "s3cr3t-pass"} and obj["all_properties"]["Secret"] == secret
    c.cloud("update", instance=PARIS, type="fake:Secretive", identifier=done["identifier"],
            properties={"Password": "n3w-password"})
    assert c.control("objects", type="fake:Secretive")[0]["write_only"] == {"Password": "n3w-password"}


# --------------------------------------------------------------------------- tags


def test_tag_on_create_vs_separate_tag_call(c):
    assert error_of(create, c, "fake:TaggedLate", {"Tags": MARKERS}).code == "TagsNotAccepted"
    ident = create(c, "fake:TaggedLate", {"Description": "x"})["done"]["identifier"]
    tagged = c.cloud("tag", instance=PARIS, type="fake:TaggedLate", identifier=ident, tags=MARKERS)["done"]
    assert {t["Key"] for t in tagged["properties"]["Tags"]} == {t["Key"] for t in MARKERS}
    untagged = c.cloud("untag", instance=PARIS, type="fake:TaggedLate", identifier=ident,
                       keys=["buldoz:address"])["done"]
    assert "buldoz:address" not in {t["Key"] for t in untagged["properties"]["Tags"]}
    # tag_api separate: tags never through update
    ident2 = create(c, "fake:Tagged", {"Name": "web", "Tags": MARKERS})["done"]["identifier"]
    err = error_of(c.cloud, "update", instance=PARIS, type="fake:Tagged", identifier=ident2, properties={"Tags": []})
    assert err.code == "TagsViaTagApi"
    # tag_api inline: tags through update
    single = create(c, "fake:Single", {"Name": "one"})["done"]["identifier"]
    c.cloud("update", instance=PARIS, type="fake:Single", identifier=single, properties={"Tags": MARKERS})


@pytest.mark.parametrize(
    ("profile", "key", "ok"),
    [("aws", "buldoz:stack", True), ("gcp", "buldoz:stack", False), ("gcp", "buldoz-stack", True),
     ("azure", "buldoz/stack", False), ("azure", "buldoz:stack", True)],
)
def test_tag_rules_per_profile(c, profile, key, ok):
    c.control("profile", instance=PARIS, name=profile)
    tags = [{"Key": key, "Value": "demo"}]
    if ok:
        create(c, "fake:Tagged", {"Name": "web", "Tags": tags})
    else:
        assert error_of(create, c, "fake:Tagged", {"Name": "web", "Tags": tags}).error_class == "Invalid"


def test_gcp_value_rules(c):
    c.control("profile", instance=PARIS, name="gcp")
    err = error_of(create, c, "fake:Tagged", {"Name": "web", "Tags": [{"Key": "k", "Value": "Net/VPC"}]})
    assert err.code == "InvalidTagValue"


# --------------------------------------------------------------------------- composites


def test_composite_steps_reset_and_delete_steps(c):
    err = error_of(create, c, "fake:Composite", {"Name": "bucket-1", "Versioning": "Enabled"})
    assert err.code == "NotInCreateStep"
    assert error_of(create, c, "fake:Composite", {"Name": "bucket-1", "Tags": MARKERS}).code == "TagsNotAccepted"
    ident = create(c, "fake:Composite", {"Name": "bucket-1"})["done"]["identifier"]
    upd = lambda props, step=None: c.cloud("update", instance=PARIS, type="fake:Composite",  # noqa: E731
                                          identifier=ident, properties=props, step=step)
    assert error_of(upd, {"Versioning": "Enabled"}).code == "StepRequired"
    upd({"Tags": MARKERS}, "tags")
    assert upd({"Versioning": "Enabled"}, "versioning")["done"]["properties"]["Versioning"] == "Enabled"
    assert upd({"Encryption": {"Algorithm": "KMS"}}, "encryption")["done"]["properties"]["Encryption"]
    assert "Encryption" not in upd({}, "encryption")["done"]["properties"]  # reset
    assert c.cloud("delete", instance=PARIS, type="fake:Composite", identifier=ident, step="empty")["done"]["emptied"]
    c.cloud("delete", instance=PARIS, type="fake:Composite", identifier=ident, step="delete")


# --------------------------------------------------------------------------- collections


def test_exclusive_collection_children_and_dependency_violation(c):
    parent = create(c, "fake:Parent", {"Name": "sg", "Tags": MARKERS})["done"]["identifier"]
    err = error_of(create, c, "fake:Rule", {"ParentId": "parent-nope", "Port": 443, "Cidr": "10.0.0.0/8"})
    assert err.code == "ParentNotFound"
    rule = create(c, "fake:Rule", {"ParentId": parent["Id"], "Port": 443, "Cidr": "10.0.0.0/8"})["done"]
    dup = error_of(create, c, "fake:Rule", {"ParentId": parent["Id"], "Port": 443, "Cidr": "10.0.0.0/8"})
    assert dup.error_class == "AlreadyExists"
    listed = c.cloud("list", instance=PARIS, type="fake:Rule", selector={"children_of": {"parent_id": parent["Id"]}})
    assert [i["identifier"] for i in listed["items"]] == [rule["identifier"]] and listed["done"]
    err = error_of(c.cloud, "delete", instance=PARIS, type="fake:Parent", identifier=parent)
    assert err.error_class == "DependencyViolation"
    c.cloud("delete", instance=PARIS, type="fake:Rule", identifier=rule["identifier"])
    c.cloud("delete", instance=PARIS, type="fake:Parent", identifier=parent)


def test_additive_member(c):
    group = create(c, "fake:Additive", {"Name": "g", "Tags": MARKERS})["done"]["identifier"]
    member = create(c, "fake:Member", {"GroupId": group["Id"], "MemberName": "alice"})["done"]
    assert member["identifier"] == {"GroupId": group["Id"], "MemberName": "alice"}
    assert error_of(c.cloud, "delete", instance=PARIS, type="fake:Additive", identifier=group).error_class == (
        "DependencyViolation"
    )


# --------------------------------------------------------------------------- observe


def test_selectors(c):
    a = create(c, "fake:Tagged", {"Name": "a", "Tags": MARKERS})["done"]["identifier"]
    create(c, "fake:Tagged", {"Name": "b"})
    owned = c.cloud("list", instance=PARIS, type="fake:Tagged",
                    selector={"by_owner": {"tags": {"buldoz:stack": "demo"}}})
    assert [i["identifier"] for i in owned["items"]] == [a]
    by_ids = c.cloud("list", instance=PARIS, type="fake:Tagged",
                     selector={"by_ids": [a, {"Id": "tagged-ffffffff"}]})
    assert [i["identifier"] for i in by_ids["items"]] == [a] and by_ids["absent"] == [{"Id": "tagged-ffffffff"}]
    err = error_of(c.cloud, "list", instance=PARIS, type="fake:Tagged", selector={"children_of": {}})
    assert err.code == "UnsupportedSelector"


def test_unowned_since(c):
    t0 = time.time() - 1
    create(c, "fake:Tagged", {"Name": "owned", "Tags": MARKERS})
    orphan = create(c, "fake:Tagged", {"Name": "orphan"})["done"]["identifier"]
    found = c.cloud("list", instance=PARIS, type="fake:Tagged", selector={"unowned_since": {"since": t0}})
    assert [i["identifier"] for i in found["items"]] == [orphan]
    later = c.cloud("list", instance=PARIS, type="fake:Tagged", selector={"unowned_since": {"since": time.time() + 60}})
    assert later["items"] == []


def test_single_has_no_list_api(c):
    ident = create(c, "fake:Single", {"Name": "one"})["done"]["identifier"]
    err = error_of(c.cloud, "list", instance=PARIS, type="fake:Single", selector={"by_ids": [ident]})
    assert err.code == "NoListApi"
    assert c.cloud("read", instance=PARIS, type="fake:Single", identifier=ident)["identifier"] == ident


# --------------------------------------------------------------------------- LRO


def test_lro_create_and_delete(c):
    pending = create(c, "fake:Slow", {"Name": "db", "Tags": MARKERS})["pending"]
    ident = pending["identifier"]
    assert c.cloud("read", instance=PARIS, type="fake:Slow", identifier=ident)["status"] == "creating"
    assert "pending" in c.cloud("poll", token=pending["token"])
    assert "pending" in c.cloud("poll", token=pending["token"])
    done = c.cloud("poll", token=pending["token"])["done"]
    assert done["status"] == "available"
    c.control("lro", type="fake:Slow", polls=0)
    deleting = c.cloud("delete", instance=PARIS, type="fake:Slow", identifier=ident)["pending"]
    assert c.cloud("poll", token=deleting["token"])["done"]["deleted"]
    assert error_of(c.cloud, "read", instance=PARIS, type="fake:Slow", identifier=ident).error_class == "NotFound"


# --------------------------------------------------------------------------- faults


def test_lag(c):
    c.control("lag", type="fake:Tagged", reads=2)
    ident = create(c, "fake:Tagged", {"Name": "web"})["done"]["identifier"]
    for _ in range(2):
        assert error_of(c.cloud, "read", instance=PARIS, type="fake:Tagged", identifier=ident).error_class == "NotFound"
    assert c.cloud("read", instance=PARIS, type="fake:Tagged", identifier=ident)["identifier"] == ident
    c.cloud("update", instance=PARIS, type="fake:Tagged", identifier=ident, properties={"Size": 9})
    assert c.cloud("read", instance=PARIS, type="fake:Tagged", identifier=ident)["properties"]["Size"] == 1  # stale
    c.cloud("read", instance=PARIS, type="fake:Tagged", identifier=ident)
    assert c.cloud("read", instance=PARIS, type="fake:Tagged", identifier=ident)["properties"]["Size"] == 9


def test_lag_of_write_results(c):
    """`results`: the write's own result is stale too (a provider reading back from a stale replica)."""
    c.control("lag", type="fake:Tagged", reads=2, results=True)
    ident = create(c, "fake:Tagged", {"Name": "web"})["done"]["identifier"]
    for _ in range(2):
        error_of(c.cloud, "read", instance=PARIS, type="fake:Tagged", identifier=ident)
    done = c.cloud("update", instance=PARIS, type="fake:Tagged", identifier=ident, properties={"Size": 9})["done"]
    assert done["properties"]["Size"] == 1  # read back stale: one of the two lagging reads
    assert c.cloud("read", instance=PARIS, type="fake:Tagged", identifier=ident)["properties"]["Size"] == 1
    assert c.cloud("read", instance=PARIS, type="fake:Tagged", identifier=ident)["properties"]["Size"] == 9


def test_list_lag(c):
    """A new object is missing from searches (by_owner…) for `lists` calls; reads see it at once."""
    c.control("list_lag", type="fake:Tagged", lists=2)
    tags = [{"Key": "buldoz:stack", "Value": "s1"}]
    ident = create(c, "fake:Tagged", {"Name": "web", "Tags": tags})["done"]["identifier"]
    assert c.cloud("read", instance=PARIS, type="fake:Tagged", identifier=ident)["identifier"] == ident
    owner = {"by_owner": {"tags": {"buldoz:stack": "s1"}}}
    by_ids = c.cloud("list", instance=PARIS, type="fake:Tagged", selector={"by_ids": [ident]})
    assert [v["identifier"] for v in by_ids["items"]] == [ident]  # by identifier: no index
    for _ in range(2):
        assert c.cloud("list", instance=PARIS, type="fake:Tagged", selector=owner)["items"] == []
    assert [v["identifier"] for v in c.cloud("list", instance=PARIS, type="fake:Tagged", selector=owner)["items"]] \
        == [ident]
    c.cloud("tag", instance=PARIS, type="fake:Tagged", identifier=ident, tags=[{"Key": "team", "Value": "x"}])
    assert c.cloud("list", instance=PARIS, type="fake:Tagged", selector=owner)["items"] == []  # retagged: lags again


def test_list_pages(c):
    """control.list_pages: a listing answers in pages, all but the last empty
    (``next_token``, sent back); lookups by identifier stay one page; the
    provider capability follows control.observe_progress (05 § observe)."""
    a = create(c, "fake:Tagged", {"Name": "a", "Tags": MARKERS})["done"]["identifier"]
    c.control("list_pages", pages=3, type="fake:Tagged")
    owner = {"by_owner": {"tags": {"buldoz:stack": "demo"}}}
    first = c.cloud("list", instance=PARIS, type="fake:Tagged", selector=owner)
    assert (first["items"], first["next_token"]) == ([], "1")
    second = c.cloud("list", instance=PARIS, type="fake:Tagged", selector=owner, next_token="1")
    assert (second["items"], second["next_token"]) == ([], "2")
    last = c.cloud("list", instance=PARIS, type="fake:Tagged", selector=owner, next_token="2")
    assert [i["identifier"] for i in last["items"]] == [a] and "next_token" not in last
    by_ids = c.cloud("list", instance=PARIS, type="fake:Tagged", selector={"by_ids": [a]})
    assert [i["identifier"] for i in by_ids["items"]] == [a] and "next_token" not in by_ids
    assert "next_token" not in c.cloud("list", instance=PARIS, type="fake:TaggedLate", selector=owner)
    c.control("list_pages", pages=None, type="fake:Tagged")
    assert "next_token" not in c.cloud("list", instance=PARIS, type="fake:Tagged", selector=owner)

    assert c.cloud("config")["observe_progress"] is True
    c.control("observe_progress", on=False)
    assert c.cloud("config")["observe_progress"] is False


def test_list_lag_of_find_by_token(c):
    """find_by_token is a search too (EC2's client-token filter): it lags like a list."""
    c.control("list_lag", type="fake:Tagged", lists=1)
    c.cloud("create", instance=PARIS, type="fake:Tagged", properties={"Name": "tok"}, client_token="t-1")
    assert c.cloud("find_by_token", instance=PARIS, type="fake:Tagged", client_token="t-1")["items"] == []
    [found] = c.cloud("find_by_token", instance=PARIS, type="fake:Tagged", client_token="t-1")["items"]
    assert found["properties"]["Name"] == "tok"


def test_throttle(c):
    c.control("throttle", family="mutate", rate=2)
    create(c, "fake:TaggedLate", {})
    create(c, "fake:TaggedLate", {})
    err = error_of(create, c, "fake:TaggedLate", {})
    assert err.error_class == "Throttled" and err.retry_after == 0.5
    c.control("throttle", family="mutate", rate=None)
    create(c, "fake:TaggedLate", {})


def test_fail_n_times_and_by_address(c):
    c.control("fail", op="create", error="Transient", times=2)
    for _ in range(2):
        assert error_of(create, c, "fake:TaggedLate", {}).error_class == "Transient"
    create(c, "fake:TaggedLate", {})
    c.control("fail", op="create", type="fake:Tagged", address="net/vpc", error={"class": "QuotaExceeded"})
    create(c, "fake:Tagged", {"Name": "other"})  # no address tag: not matched
    assert error_of(create, c, "fake:Tagged", {"Name": "web", "Tags": MARKERS}).error_class == "QuotaExceeded"


def test_lose_response(c):
    c.control("lose_response", op="create", type="fake:Tagged")
    assert error_of(create, c, "fake:Tagged", {"Name": "web"}).code == "ResponseLost"
    assert len(c.control("objects", type="fake:Tagged")) == 1  # performed nonetheless (C2)


def test_crash_at_c2_abandon(daemon):
    harness, engine = daemon(), daemon()
    harness.control("crash_at", point="C2", op="create", type="fake:Tagged")
    outcome: dict = {}

    def engine_call():
        try:
            outcome["result"] = create(engine, "fake:Tagged", {"Name": "web"}, client_token="ct")
        except ConnectionDropped:
            outcome["dropped"] = True

    thread = threading.Thread(target=engine_call)
    thread.start()
    event = harness.control("wait_event", timeout=10)
    assert event["point"] == "C2" and event["op"] == "create" and event["client_token"] == "ct"
    assert event["done_pid"].startswith("fake/")
    harness.control("abandon", event_id=event["id"])
    thread.join(timeout=10)
    assert outcome == {"dropped": True}
    assert len(harness.control("objects", type="fake:Tagged")) == 1  # the call happened


def test_crash_at_c3_release(daemon):
    harness, engine = daemon(), daemon()
    harness.control("crash_at", point="C3", type="fake:Slow")
    outcome: dict = {}
    thread = threading.Thread(target=lambda: outcome.update(r=create(engine, "fake:Slow", {"Name": "db"})))
    thread.start()
    event = harness.control("wait_event", timeout=10)
    assert event["point"] == "C3" and event["pending"]["token"].startswith("op-")
    harness.control("release", event_id=event["id"])
    thread.join(timeout=10)
    assert outcome["r"]["pending"]["token"] == event["pending"]["token"]


def test_crash_points_are_backend_side_only(c):
    assert error_of(c.control, "crash_at", point="C4").code == "BackendSidePointsOnly"


# --------------------------------------------------------------------------- misc


def test_calls_log_and_out_of_band(c):
    c.control("create", instance=PARIS, type="fake:Tagged", properties={"Name": "foreign"})
    create(c, "fake:Tagged", {"Name": "web"}, client_token="tok")
    calls = c.control("calls")
    assert [(x["op"], x["type"], x["client_token"]) for x in calls] == [("create", "fake:Tagged", "tok")]
    assert len(calls[0]["args_digest"]) == 16
    assert len(c.control("objects", type="fake:Tagged")) == 2


def test_out_of_band_mutate_and_delete(c):
    done = create(c, "fake:Tagged", {"Name": "web"})["done"]
    after = c.control("mutate", pid=done["pid"], patch={"Size": 42})
    assert after["properties"]["Size"] == 42 and after["etag"] == '"2"'
    c.control("delete", pid=done["pid"])
    err = error_of(c.cloud, "read", instance=PARIS, type="fake:Tagged", identifier=done["identifier"])
    assert err.error_class == "NotFound"


def test_whoami_config_secrets_reset(c):
    me = c.cloud("whoami", credentials={"account": "222222222222", "principal": "fake:role/apply"})
    assert me == {"principal": "fake:role/apply", "identity": {"partition": "fake", "account": "222222222222"}}
    assert error_of(c.cloud, "whoami", credentials={}).error_class == "Forbidden"
    assert c.cloud("config", instance=PARIS) == {"extension": True, "profile": "aws", "owned_types": True,
                                                 "observe_progress": True, "update_applied": True, "permissions": "on",
                                                 "permissions_inject": None, "impure_functions": [],
                                                 "function_hashes": {}}
    # 20 § Purity contract (FN3): an impure function, a declared entry hash overridden
    assert c.control("functions", impure=["fake::concat"], hashes={"fake::echo": "sha256:1"}) == {
        "impure": ["concat"], "hashes": {"fake::echo": "sha256:1"}}
    assert c.control("functions", hashes={"fake::echo": None}) == {"impure": ["concat"], "hashes": {}}
    assert c.cloud("config", instance=PARIS)["impure_functions"] == ["concat"]
    c.control("extension", on=False, instance=PARIS)
    assert c.cloud("config", instance=PARIS)["extension"] is False
    assert c.cloud("config", instance=OHIO)["extension"] is True
    c.cloud("put_secret", uri="ssm:/ci/key", value="v1", tags={"pid": "p", "generation": "1"})
    assert c.cloud("get_secret", uri="ssm:/ci/key") == {"value": "v1", "tags": {"pid": "p", "generation": "1"},
                                                         "version": 1}
    c.control("reset")
    assert c.control("calls") == [] and c.control("objects") == []
    assert error_of(c.cloud, "get_secret", uri="ssm:/ci/key").error_class == "NotFound"


def test_unknown_method(c):
    assert error_of(c.call, "cloud.nope").code == "BadRequest"


def test_credentials_principal_logged_denied_and_expiring(c):
    """Step 12: the call log names who called (principal, phase); denied
    principals get Forbidden; an expiring session answers ExpiredToken."""
    creds = {"principal": "fake:111111111111:role/apply", "account": "111111111111", "session": "s1"}
    auth = {"phase": "apply", "credentials": creds}
    c.cloud("create", instance=PARIS, type="fake:Opaque", properties={"Payload": "p"}, auth=auth)
    c.cloud("list", instance=PARIS, type="fake:Tagged", selector={"by_ids": []},
                 auth={"phase": "observe", "credentials": None})
    log = c.control("calls")
    assert [(c["op"], c["principal"], c["phase"]) for c in log] == [
        ("create", "fake:111111111111:role/apply", "apply"), ("list", "ambient", "observe")]

    c.control("expire_credentials", session="s1", after=1)
    with pytest.raises(CloudError) as exc:
        for _ in range(2):
            c.cloud("create", instance=PARIS, type="fake:Opaque", properties={"Payload": "q"}, auth=auth)
    assert exc.value.error_class == "Transient" and exc.value.code == "ExpiredToken"
    fresh = {**creds, "session": "s2"}
    c.cloud("create", instance=PARIS, type="fake:Opaque", properties={"Payload": "r"},
                 auth={"phase": "apply", "credentials": fresh})

    other = {"phase": "apply", "credentials": {**fresh, "account": "999999999999"}}
    with pytest.raises(CloudError) as exc:
        c.cloud("create", instance=PARIS, type="fake:Opaque", properties={"Payload": "s"}, auth=other)
    assert exc.value.error_class == "Forbidden"
    c.control("deny_credentials", principal=creds["principal"])
    with pytest.raises(CloudError) as exc:
        c.cloud("create", instance=PARIS, type="fake:Opaque", properties={"Payload": "t"},
                     auth={"phase": "apply", "credentials": fresh})
    assert exc.value.error_class == "Forbidden" and exc.value.code == "AccessDenied"
    refused = [c for c in c.control("calls") if c.get("error")]
    assert [c["error"] for c in refused] == ["ExpiredToken", "AccessDenied", "AccessDenied"]


def test_inventory_lists_unowned_objects_only(c):
    c.control("create", instance=PARIS, type="fake:Tagged",
                   properties={"Name": "legacy", "Tags": [{"Key": "legacy", "Value": "yes"}]})
    c.control("create", instance=PARIS, type="fake:Tagged",
                   properties={"Name": "owned", "Tags": [{"Key": "legacy", "Value": "yes"}, *MARKERS]})
    found = c.cloud("list", instance=PARIS, type="fake:Tagged", selector={"inventory": {"tags": {"legacy": "yes"}}})
    assert [i["properties"]["Name"] for i in found["items"]] == ["legacy"]


def test_respell_omit_leaves_out_a_nested_default(c):
    """`omit:<key>=<value>`: reads leave out every nested key holding that value (AWS Budgets' ThresholdType)."""
    c.control("respell", type="fake:Tagged", property="Tags", how="omit:Value=PERCENTAGE")
    tags = [{"Key": "a", "Value": "PERCENTAGE"}, {"Key": "b", "Value": "ABSOLUTE"}]
    ident = create(c, "fake:Tagged", {"Name": "omit", "Tags": tags})["done"]["identifier"]
    view = c.cloud("read", instance=PARIS, type="fake:Tagged", identifier=ident)
    assert view["properties"]["Tags"] == [{"Key": "a"}, {"Key": "b", "Value": "ABSOLUTE"}]
    assert error_of(c.control, "respell", type="fake:Tagged", property="Tags", how="omit:Value").error_class
