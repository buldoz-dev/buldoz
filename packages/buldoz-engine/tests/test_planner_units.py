"""Unit checks of knowledge.py and diff.py helpers (behaviour: conformance/planner)."""

from __future__ import annotations

from pathlib import Path

from buldoz_core.registry import Bundle
from buldoz_engine.diff import tags_from_map, tags_to_map
from buldoz_engine.knowledge import Knowledge, KnowledgeResolver, contains_unknown, hmac_value, unknown

FAKE = Path(__file__).resolve().parents[3] / "docs" / "specs" / "m0" / "fake-registry"


def _knowledge(nodes, rows=None, secrets=None):
    bundle = Bundle.open(FAKE)
    nodes = {n["address"]: n for n in nodes}
    entries = {a: bundle.entry(n["type"]) for a, n in nodes.items()}
    ctx = {a: {"partition": "fake", "account": "111122223333", "region": "eu-west-3"} for a in nodes}
    return Knowledge(nodes=nodes, entries=entries, ctx=ctx, rows=rows or {}, observations=None,
                     store_id="s" * 26, stack="demo", secrets=secrets)


def _node(address, type_, props):
    return {"address": address, "type": f"fake:{type_}", "backend": "fake.main", "properties": props,
            "origin": {"file": "m.py", "line": 1}}


def test_interp_with_unknown_part_stays_an_interp():
    k = _knowledge([_node("t", "Tagged", {}), _node("s", "Single", {
        "Name": "s", "Value": {"$t": "interp", "parts": ["id=", {"$t": "ref", "address": "t", "path": ["Id"]}]}})])
    k.replaced.add("t")
    value = k.desired("s")["Value"]
    assert value == {"$t": "interp", "parts": ["id=", unknown("t", ["Id"])]}
    assert contains_unknown(value) and k.certain("t", ("Id",))


def test_interp_known_parts_are_written_as_json():
    """Non-string parts, a map included, are text now (interp_text), not unknowns."""
    rows = {"t": {"status": "live", "applied_inputs": {}, "generation": 0,
                  "observed": {"Id": "tagged-1", "Labels": ["a", "b"]}}}
    k = _knowledge([_node("t", "Tagged", {}), _node("s", "Single", {"Name": "s", "Value": {"$t": "interp", "parts": [
        {"$t": "ref", "address": "t", "path": ["Labels"]}, "/", {"$t": "lit", "v": {"on": True, "n": None}}]}})], rows)
    assert k.desired("s")["Value"] == '["a", "b"]/{"on": true, "n": null}'


def test_cel_over_an_unknown_stays_a_cel():
    """08 § Unknowns (proposal): evaluated at apply, alone or as an interp part."""
    cel = {"$t": "cel", "src": "v + '!'", "env": {"v": {"$t": "ref", "address": "t", "path": ["Id"]}}}
    k = _knowledge([_node("t", "Tagged", {}), _node("s", "Single", {
        "Name": "s", "Value": {"$t": "interp", "parts": ["id=", cel]}})])
    k.replaced.add("t")
    part = {"$t": "cel", "src": "v + '!'", "env": {"v": unknown("t", ["Id"])}}
    assert k.desired("s")["Value"] == {"$t": "interp", "parts": ["id=", part]}
    rows = {"t": {"status": "live", "applied_inputs": {}, "observed": {"Id": "tagged-1"}, "generation": 0}}
    k = _knowledge([_node("t", "Tagged", {}), _node("s", "Single", {"Name": "s", "Value": cel})], rows)
    assert k.desired("s")["Value"] == "tagged-1!"


def test_existing_row_attributes_are_known_unless_replaced():
    rows = {"t": {"status": "live", "applied_inputs": {}, "observed": {"Id": "tagged-1"}, "generation": 0}}
    k = _knowledge([_node("t", "Tagged", {})], rows)
    assert k.attribute("t", ("Id",)) == "tagged-1"
    k.replaced.add("t")
    assert contains_unknown(k.attribute("t", ("Id",)))


def test_provider_computed_is_uncertain():
    rows = {"t": {"status": "live", "applied_inputs": {}, "observed": {"Endpoint": "e"}, "generation": 0}}
    k = _knowledge([_node("t", "Tagged", {})], rows)
    k.updated.add("t")
    assert contains_unknown(k.attribute("t", ("Endpoint",))) and not k.certain("t", ("Endpoint",))


def test_secret_refs_become_hmacs_or_unknowns():
    node = _node("x", "Secretive", {"Password": {"$t": "secret", "ref": "env:PW"}})
    assert _knowledge([node], secrets={"env:PW": "v"}).desired("x")["Password"]["$t"] == "hmac"
    assert contains_unknown(_knowledge([node], secrets=None).desired("x")["Password"])


def test_hmac_is_keyed_and_deterministic():
    a = hmac_value("k1", b"key", {"b": 1, "a": 2})
    assert a == hmac_value("k1", b"key", {"a": 2, "b": 1}) and a != hmac_value("k1", b"other", {"a": 2, "b": 1})


def test_tags_round_trip_list_kv():
    tags = [{"Key": "b", "Value": "2"}, {"Key": "a", "Value": "1"}]
    assert tags_from_map(tags_to_map(tags, "list_kv"), "list_kv") == sorted(tags, key=lambda t: t["Key"])


def test_knowledge_resolver_delegates_and_answers_known():
    class Base:
        def stack_read(self, params):
            return {"value": 1}

    k = _knowledge([_node("named", "Named", {"Name": "r"})])
    resolver = KnowledgeResolver(Base(), k)
    assert resolver.stack_read({}) == {"value": 1}
    assert resolver.known({"address": "named", "path": ["Arn"]}) == {"value": "arn:fake:fake::111122223333:named/r"}


def _topo_node(address, *deps):
    return {"address": address, "properties": {}, "lifecycle": {"depends_on": list(deps)}}


def test_topo_dependencies_first_smallest_ready_address_first_cycles_last():
    from buldoz_engine.plan import _topo

    nodes = {n["address"]: n for n in (
        _topo_node("d", "a"), _topo_node("c"), _topo_node("b", "c", "missing"), _topo_node("a", "b"),
        _topo_node("y", "z"), _topo_node("z", "y"), _topo_node("e", "e"))}
    # e's self reference is not a dependency; y <-> z is a cycle: last, sorted
    assert _topo(nodes) == ["c", "b", "a", "d", "e", "y", "z"]


def test_topo_is_linear_enough_for_large_programs():
    import time

    from buldoz_engine.plan import _topo

    nodes = {f"n{i:05d}": _topo_node(f"n{i:05d}", *([f"n{i - 1:05d}"] if i % 5 else [])) for i in range(20000)}
    start = time.perf_counter()
    order = _topo(nodes)
    assert len(order) == 20000 and order[:2] == ["n00000", "n00001"]
    assert time.perf_counter() - start < 2.0  # the quadratic sort took minutes here
