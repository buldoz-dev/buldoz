"""Units of the permission requirements (18, M7.1): selectors, overlay
resource templates, the operations of plan actions, stack-mode rows and
lock entries, and the text rendering."""

from __future__ import annotations

from pathlib import Path

import pytest

from buldoz_core.registry import Bundle
from buldoz_engine.permissions import (
    KindSource,
    document,
    plan_requirements,
    render_resource,
    render_text,
    selector_covers,
    stack_requirements,
    store_requirements,
)

REGISTRY = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0" / "fake-registry"
BUNDLE = Bundle.open(str(REGISTRY))
SOURCES = {"fake": KindSource("fake")}
BACKENDS = {"fake.paris": {"kind": "fake", "config": {"account": "1", "region": "eu-west-3"}}}


def entry(type_name: str) -> dict:
    return BUNDLE.entry(type_name)


@pytest.mark.parametrize(("broad", "narrow", "covers"), [
    ({"any": True}, {"exact": "x"}, True),
    ({"exact": "x"}, {"any": True}, False),
    ({"exact": "a"}, {"exact": "a"}, True),
    ({"exact": "a*"}, {"pattern": "a*"}, False),
    ({"pattern": "a*"}, {"exact": "abc"}, True),
    ({"pattern": "a*"}, {"pattern": "ab*"}, True),
    ({"pattern": "ab*"}, {"pattern": "a*"}, False),
    ({"pattern": "a*c"}, {"pattern": "a*"}, False),
    ({"pattern": "*/x"}, {"pattern": "a*/x"}, True),
    ({"pattern": "a.c"}, {"exact": "abc"}, False),  # only `*` is special
])
def test_selector_covers(broad, narrow, covers):
    assert selector_covers(broad, narrow) is covers


def test_render_resource():
    config = {"account": "123"}
    assert render_resource("fake:{config.account}:T/{Id}", config, {"Id": "t-1"}) == {"exact": "fake:123:T/t-1"}
    assert render_resource("fake:{config.account}:T/{Id}", config, {}) == {"pattern": "fake:123:T/*"}
    unknown = {"Id": {"$t": "unknown", "from": {"address": "x", "path": ["Id"]}}}
    assert render_resource("fake:{config.account}:T/{Id}", config, unknown) == {"pattern": "fake:123:T/*"}
    assert render_resource("{Id}", config, None) == {"any": True}


def _plan(actions: list[dict]) -> dict:
    types = {a["type"] for a in actions}
    return {"stack": "dev", "backends": BACKENDS, "actions": actions,
            "registry": {t: {"entry": entry(t)} for t in types}}


def _ops(raw: list[dict]) -> set[tuple[str, str, bool]]:
    return {(r["why"][0]["address"], r["why"][0]["operation"], r["contingent"]) for r in raw}


def test_plan_action_operations():
    base = {"backend": "fake.paris"}
    actions = [
        {**base, "id": "a1", "address": "slow", "type": "fake:Slow", "kind": "create", "after": {"Name": "s"}},
        {**base, "id": "a2", "address": "late", "type": "fake:TaggedLate", "kind": "adopt", "after": {}},
        {**base, "id": "a3", "address": "comp", "type": "fake:Composite", "kind": "move", "from": {}},
        {**base, "id": "a4", "address": "tagged", "type": "fake:Tagged", "kind": "release"},
        {**base, "id": "a5", "address": "c2", "type": "fake:Composite", "kind": "resume",
         "steps": ["create", "versioning"]},
        {**base, "id": "a6", "address": "named", "type": "fake:Named", "kind": "update",
         "diff": [{"path": ["Tags", 0], "class": "config"}]},
        {**base, "id": "a7", "address": "comp2", "type": "fake:Composite", "kind": "replace.delete", "pid": "p"},
        {**base, "id": "a8", "address": "rec", "type": "fake:Tagged", "kind": "record", "diff": []},
    ]
    raw, coverage = plan_requirements(_plan(actions), sources=SOURCES)
    ops = _ops(raw)
    seen = {"observe:by_owner", "observe:by_ids"}  # the re-observation: these types are listed by owner
    assert {(a, o) for a, o, _ in ops if a == "slow"} == {
        ("slow", "create"), ("slow", "poll"), ("slow", "identify:recover"), ("slow", "observe:by_ids"),
        ("slow", "observe:by_owner")}
    assert ("slow", "identify:recover", True) in ops  # contingent: only a lost create needs it
    assert {o for a, o, _ in ops if a == "late"} == {"import", "tag"} | seen
    assert {o for a, o, _ in ops if a == "comp"} == {"update:tags"} | seen
    assert {o for a, o, _ in ops if a == "tagged"} == {"untag"} | seen
    assert {o for a, o, _ in ops if a == "c2"} == {"create", "update:versioning"} | seen
    assert {o for a, o, _ in ops if a == "named"} == {"tag", "untag"} | seen
    assert {o for a, o, _ in ops if a == "comp2"} == {"delete"} | seen  # `empty` is opt-in only
    assert {o for a, o, _ in ops if a == "rec"} == seen
    assert coverage["fake.paris"]["missing"] == []


def test_plan_reobserves_every_embedded_type():
    """◆ M7.2: applying a plan re-observes the whole stack (every type the
    artifact embeds, collection children through children_of), not only the
    types acted on."""
    actions = [{"backend": "fake.paris", "id": "a1", "address": "op", "type": "fake:Opaque", "kind": "delete"}]
    artifact = _plan(actions)
    for type_ref in ("fake:Tagged", "fake:Parent", "fake:Rule"):  # rows of the stack, no action
        artifact["registry"][type_ref] = {"entry": entry(type_ref)}
    raw, _ = plan_requirements(artifact, sources=SOURCES)
    stackwide = {(w["type"], w["operation"]) for r in raw for w in r["why"] if "address" not in w}
    assert ("fake:Tagged", "observe:by_owner") in stackwide and ("fake:Tagged", "observe:by_ids") in stackwide
    assert ("fake:Rule", "observe:children_of") in stackwide
    assert not any(t == "fake:Opaque" for t, _ in stackwide)  # acted on: its action's whys say it
    assert {r["phase"] for r in raw for w in r["why"] if "address" not in w} == {"observe"}


def test_plan_update_of_a_type_without_update_calls_is_missing():
    actions = [{"backend": "fake.paris", "id": "a1", "address": "rule", "type": "fake:Rule", "kind": "update",
                "diff": [{"path": ["Cidr"], "class": "config"}]}]
    _, coverage = plan_requirements(_plan(actions), sources=SOURCES)
    assert coverage["fake.paris"]["missing"] == [{"type": "fake:Rule", "operation": "update"}]


def test_stack_rows_removed_deposed_released_and_lock_entries():
    rows = {
        "gone": {"type": "fake:Tagged", "backend": "fake.paris", "status": "live", "identifier": {"Id": "t-9"}},
        "kept": {"type": "fake:Composite", "backend": "fake.paris", "status": "live",
                 "lifecycle": {"retain_on_delete": True}, "identifier": {"Name": "b"}},
        "old": {"type": "fake:Slow", "backend": "old.one", "status": "gone",
                "backend_config": {"kind": "fake", "config": {"account": "2"}},
                "deposed": [{"pid": "p", "identifier": {"Id": "s-1"}, "status": "live"}]},
    }
    lock = [{"kind": "inventory:fake:Tagged", "backend": {"kind": "fake", "account": "1", "region": "eu-west-3"}},
            {"kind": "lookup:fake.zones", "backend": {"kind": "fake", "account": "1", "region": "eu-west-3"}},
            {"kind": "data:mod:fn", "source": {}}]
    ir = {"backends": BACKENDS, "resources": []}
    entries = {t: entry(t) for t in ("fake:Tagged", "fake:Composite", "fake:Slow")}
    raw, coverage = stack_requirements(stack="dev", ir=ir, rows=rows, entries=entries, sources=SOURCES,
                                       lock_entries=lock)
    ops = {(r["backend"], r["why"][0].get("address", ""), r["why"][0]["operation"], r["phase"]) for r in raw}
    assert ("fake.paris", "gone", "delete", "apply") in ops
    assert ("fake.paris", "kept", "update:tags", "apply") in ops  # retain_on_delete: a release, no delete
    assert not any(a == "kept" and o == "delete" for _, a, o, _ in ops)
    assert {("old.one", "old", "delete", "apply"), ("old.one", "old", "poll", "apply")} <= ops
    assert ("fake.paris", "", "lookup:inventory", "resolve") in ops
    assert coverage["fake.paris"]["missing"] == [{"operation": "lookup:fake.zones"}]
    doc = document(mode="stack", stack="dev", requirements=raw, coverage=coverage)
    assert {r["phase"] for r in doc["requirements"]} == {"resolve", "observe", "apply"}
    text = render_text(doc)
    assert "missing: lookup:fake.zones — not in the registry's api_calls" in text
    assert "phase resolve" in text and "fake:ListTaggeds" in text


def test_store_requirements_from_the_url_alone():
    assert store_requirements("sqlite:.buldoz/state.db") == []
    reqs = store_requirements("s3://b?region=cn-north-1")
    assert {r["resource"].get("exact", r["resource"].get("pattern")) for r in reqs} == {
        "arn:aws-cn:s3:::b", "arn:aws-cn:s3:::b/*"}
    assert next(r for r in reqs if r["action"] == "s3:ListBucket")["conditions"] == []  # bucket root: no prefix
