"""PM-01, PM-02 (registry level), PM-11, PM-12, PM-18, PM-20 (18, M7.1):
`bdz permissions show` in stack and plan mode, at registry and overlay
level, aggregation, no credentials, the store's own requirements."""

from __future__ import annotations

import itertools
import json
import random
import re
import shutil
from pathlib import Path

import pytest
from backend.conftest import REGISTRY
from jsonschema import Draft202012Validator

import adapter
from conftest import EXTENSION_OFF, SPECS

SCHEMA = Draft202012Validator(json.loads((SPECS / "permissions.schema.json").read_text("utf-8")))
WRITES = {"write", "tagging", "permission_management"}
SECRET_CONFIG = '[config]\ndb_password = { secret = "env:DB_PASSWORD" }\n'
ENV = {"DB_PASSWORD": "pm-password-0123456789"}
BACKEND = "fake.default"
UNTYPED_ACTIONS = {"fake:GetResources", "fake:ListEvents", "fake:TagResource", "fake:UntagResource"}
# the engine's untyped observe needs (M7.3): the pre-apply check, the change feed — no type, no address
ENGINE_OPS = {"check_permissions": "fake:SimulatePrincipalPolicy", "events": "fake:ListEvents"}


def _write_toml(project, entry: str, extra: str = "") -> None:
    project.write_toml(extra, entry=entry)
    path = project.root / "buldoz.toml"
    path.write_text(path.read_text("utf-8").replace("[config]\n", SECRET_CONFIG, 1), "utf-8")


def _show(project, *args: str, env: dict[str, str] | None = None) -> dict:
    result = project.bdz("permissions", "show", "--json", *args, env={**ENV, **(env or {})})
    assert result.code == 0, result.stderr + result.stdout
    doc = dict(result.event("permissions.requirements"))
    doc.pop("event")
    assert list(SCHEMA.iter_errors(doc)) == []
    return doc


def _key(req: dict) -> bytes:
    return adapter.canonicalize([req["backend"], req["phase"], req["action"]]) + adapter.canonicalize(
        [req["resource"], req["conditions"]])


def _whys(doc: dict) -> set[tuple[str, str, str]]:
    return {(w.get("address", ""), w["operation"], w.get("action_id", "")) for r in doc["requirements"]
            for w in r["why"] if r["backend"] != "store" and w["operation"] not in ENGINE_OPS}


def _ops_of_key(key: str, entry: dict) -> set[str] | None:
    """The engine operations reading an api_calls key (None: never asked)."""
    if key == "observe":
        return {f"observe:{s}" for s in (entry.get("observe") or {}).get("selectors") or []}
    if key == "update:tags" and not entry.get("composite"):
        return {"tag", "untag"}
    if key.startswith("delete:"):
        step = next(s for s in entry["composite"]["delete_steps"] if s["name"] == key.split(":", 1)[1])
        return None if step.get("optional") else {key}  # no node opts into `empty` (02 § Composites)
    return {key}


# --------------------------------------------------------------------------- PM-01


def test_pm01_stack_mode_every_fake_type(project, control):
    _write_toml(project, "all_types.py")
    control.control("permissions", mode="off")  # a Buldoz provider without the capability (M7.1)
    before = _show(project)
    reqs = before["requirements"]
    assert reqs and before["mode"] == "stack" and before["stack"] == "demo-dev"
    # one requirement set per (backend, phase): aggregated (no two alike), in order
    keys = [_key(r) for r in reqs]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)
    assert {r["backend"] for r in reqs} == {BACKEND}  # SQLite store: no engine requirement
    assert {r["phase"] for r in reqs} == {"observe", "apply"}
    # read-only phases hold no write
    assert [r for r in reqs if r["phase"] in ("observe", "resolve") and set(r["labels"]) & WRITES] == []
    # every operation the registry declares appears in a why, with its actions
    bundle = adapter.open_bundle(str(REGISTRY))
    used = {(w["type"], w["operation"]) for r in reqs for w in r["why"]}
    actions = {(w["type"], r["action"]) for r in reqs for w in r["why"]}
    assert {t for t, _ in used} == set(bundle.types())
    for type_name in bundle.types():
        entry = bundle.entry(type_name)
        for key, listed in entry["api_calls"].items():
            ops = _ops_of_key(key, entry)
            if ops is None:
                assert not any(op == key for t, op in used if t == type_name), (type_name, key)
                continue
            assert ops & {op for t, op in used if t == type_name}, (type_name, key)
            assert {(type_name, a) for a in listed} <= actions, (type_name, key)
    coverage = before["coverage"][BACKEND]
    level = "overlay" if EXTENSION_OFF else "registry"
    assert (coverage["level"], coverage["plain"], coverage["unknown_types"], coverage["missing"]) == (
        level, EXTENSION_OFF, [], [])
    assert set(coverage["types"].values()) == {level}
    assert before["summary"]["requirements"] == len(reqs)

    # the capability (M7.2): every operation still answered, by the provider, never more than api_calls
    control.control("permissions", mode="on")
    provided = _show(project)
    coverage = provided["coverage"][BACKEND]
    if EXTENSION_OFF:  # plain: the provider is not asked
        assert provided == before
    else:
        assert (coverage["level"], coverage["codec"], set(coverage["types"].values())) == (
            "provider", "default", {"provider"})
        assert {r["source"] for r in provided["requirements"]} == {"provider"}
        assert {(w["type"], w["operation"]) for r in provided["requirements"] for w in r["why"]
                if w["operation"] not in ENGINE_OPS} == used
        for r in provided["requirements"]:
            for w in r["why"]:
                if w["operation"] in ENGINE_OPS:  # M7.3: observe, any resource
                    assert (r["phase"], r["action"], r["resource"]) == (
                        "observe", ENGINE_OPS[w["operation"]], {"any": True})
                    continue  # typed actions come from the entry's api_calls (untyped: the fake's own;
                # an update api_calls does not list: the fake's Update<Type>, ◆ M7.2)
                listed = {a for v in bundle.entry(w["type"])["api_calls"].values() for a in v}
                listed.add("fake:Update" + w["type"].split(":", 1)[1])
                assert r["action"] in listed or r["action"] in UNTYPED_ACTIONS, (w, r["action"])

    # the same program with its rows: the same document, byte for byte (--format json)
    assert project.bdz("apply", "--yes", env=ENV).code == 0
    first = project.bdz("permissions", "show", "--format", "json", env=ENV)
    second = project.bdz("permissions", "show", "--format", "json", env=ENV)
    assert first.code == second.code == 0 and first.stdout == second.stdout
    after = json.loads(first.stdout)
    assert after == provided or not EXTENSION_OFF and _whys(after) == _whys(provided)


# --------------------------------------------------------------------------- PM-02


def test_pm02_plan_mode_exactly_the_planned_operations(project):
    _write_toml(project, "change.py")
    assert project.bdz("apply", "--yes", env=ENV).code == 0
    plan = project.bdz("plan", "--json", "-c", "v=2", env=ENV)
    assert plan.code == 0, plan.stderr
    event = plan.event("plan")
    ids = {a["address"]: a["id"] for a in event["actions"]}
    assert {(a["address"], a["kind"]) for a in event["actions"]} == {
        ("comp", "update"), ("opaque", "delete"), ("tagged", "create")}

    doc = _show(project, "--plan", event["plan_path"])
    assert doc["mode"] == "plan" and doc["plan_hash"] == event["plan_hash"]
    assert _whys(doc) == {
        ("tagged", "create", ids["tagged"]), ("tagged", "identify:recover", ids["tagged"]),
        ("tagged", "observe:by_ids", ids["tagged"]), ("tagged", "observe:by_owner", ids["tagged"]),
        ("comp", "update:versioning", ids["comp"]), ("comp", "observe:by_ids", ids["comp"]),
        ("comp", "observe:by_owner", ids["comp"]),
        ("opaque", "delete", ids["opaque"]), ("opaque", "observe:by_ids", ids["opaque"]),
    }
    # no update:encryption, no delete:empty: only the planned operations' actions
    applied = {r["action"] for r in doc["requirements"] if r["phase"] == "apply"}
    assert applied == {"fake:CreateTagged", "fake:PutVersioning", "fake:DeleteOpaque"}
    if EXTENSION_OFF:  # the overlay narrows: the composite's derived name, the new object's unknown id
        resources = {r["action"]: r["resource"] for r in doc["requirements"]}
        assert resources["fake:PutVersioning"] == {"exact": "fake:000000000001:Composite/pm-bucket"}
        assert resources["fake:CreateTagged"] == {"pattern": "fake:000000000001:Tagged/*"}
    else:  # the provider (M7.2): the objects acted on, from the store's rows; ownership conditions
        by_action = {r["action"]: r for r in doc["requirements"]}
        assert {r["source"] for r in doc["requirements"]} == {"provider"}
        assert by_action["fake:PutVersioning"]["resource"] == {"exact": "fake:000000000001:Composite/pm-bucket"}
        # the fake numbers objects from one counter shared by concurrent creates: the exact
        # object, whatever its number
        opaque = by_action["fake:DeleteOpaque"]["resource"]
        assert set(opaque) == {"exact"} and re.fullmatch(
            r"fake:000000000001:Opaque/opaque-[0-9a-f]{8}", opaque["exact"]), opaque
        assert by_action["fake:CreateTagged"]["resource"] == {"pattern": "fake:000000000001:Tagged/*"}
        assert {(c["kind"], c["key"]) for c in by_action["fake:CreateTagged"]["conditions"]} == {
            ("request_tag", "buldoz:stack"), ("request_tag", "buldoz:managed-by")}
        assert {(c["kind"], c["key"]) for c in by_action["fake:PutVersioning"]["conditions"]} == {
            ("resource_tag", "buldoz:stack"), ("resource_tag", "buldoz:managed-by")}
        assert by_action["fake:DeleteOpaque"]["conditions"] == []  # untagged: no ownership condition
        lists = [r for r in doc["requirements"] if r["action"].startswith("fake:List")]
        assert lists and all(r["resource"] == {"any": True} and r["conditions"] == [] for r in lists)

    # filters: a phase, a target, contingent requirements
    only = _show(project, "--plan", event["plan_path"], "--phase", "apply", "--target", "comp")
    assert _whys(only) == {("comp", "update:versioning", ids["comp"])}
    text = project.bdz("permissions", "show", "--plan", event["plan_path"], env=ENV)
    assert text.code == 0 and "fake:PutVersioning" in text.stdout and "comp update:versioning" in text.stdout
    assert "plan mode" in text.stdout and "phase apply" in text.stdout


# --------------------------------------------------------------------------- PM-11


def _registry_without_api_calls(tmp_path, type_name: str):
    bundle = adapter.open_bundle(str(REGISTRY))
    entries = []
    for name in bundle.types():
        entry = bundle.entry(name)
        if name == type_name:
            entry.pop("api_calls")
        entries.append(entry)
    out = tmp_path / "registry"
    adapter.build_bundle(str(out), bundle.ns, bundle.version + "-pm11", entries)
    for side in ("normalizers", "provenance.json"):
        src = REGISTRY / side
        if src.is_dir() and not (out / side).exists():
            shutil.copytree(src, out / side)
        elif src.is_file() and not (out / side).exists():
            shutil.copy(src, out / side)
    return out


def test_pm11_registry_overlay_and_unknown_fallbacks(project, control, tmp_path):
    import buldoz_fake

    _write_toml(project, "change.py")
    overlays = str(Path(buldoz_fake.__file__).parent / "overlays")

    # a Buldoz provider without the capability: the registry's api_calls
    control.control("extension", on=True)
    control.control("permissions", mode="off")
    doc = _show(project)
    coverage = doc["coverage"][BACKEND]
    assert (coverage["level"], coverage["plain"]) == ("registry", False)
    assert doc["requirements"] and all(
        (r["resource"], r["conditions"], r["certainty"], r["source"]) == ({"any": True}, [], "possible", "registry")
        for r in doc["requirements"])

    # plain mode: the overlay's permissions section, else unknown (exit 0, nothing else changes)
    control.control("extension", on=False)
    doc = _show(project, env={"BULDOZ_PLAIN_OVERLAYS": overlays})
    coverage = doc["coverage"][BACKEND]
    assert (coverage["level"], coverage["plain"]) == ("overlay", True)
    assert {r["source"] for r in doc["requirements"]} == {"overlay"}
    create = [r for r in doc["requirements"] if r["action"] == "fake:CreateComposite"]
    assert [r["resource"] for r in create] == [{"exact": "fake:000000000001:Composite/pm-bucket"}]
    lists = [r for r in doc["requirements"] if r["phase"] == "observe" and r["action"].startswith("fake:List")]
    assert lists and all(r["resource"] == {"any": True} for r in lists)  # lists are never narrowed

    bare = tmp_path / "bare-overlays"
    bare.mkdir()
    overlay = json.loads((Path(overlays) / "fake.json").read_text("utf-8"))
    overlay.pop("permissions")
    (bare / "fake.json").write_text(json.dumps(overlay), "utf-8")
    doc = _show(project, env={"BULDOZ_PLAIN_OVERLAYS": str(bare)})
    coverage = doc["coverage"][BACKEND]
    assert coverage["level"] == "none" and doc["requirements"] == []
    assert {u["type"] for u in coverage["unknown_types"]} == {"fake:Composite", "fake:Opaque"}
    assert "create" in coverage["unknown_types"][0]["operations"]
    assert doc["summary"]["unknown_backends"] == 1
    text = project.bdz("permissions", "show", env={**ENV, "BULDOZ_PLAIN_OVERLAYS": str(bare)})
    assert text.code == 0 and "unknown: fake:Opaque" in text.stdout and "1 backend unknown" in text.stdout

    # an entry without api_calls: listed unknown, the backend's coverage none, exit 0
    control.control("extension", on=True)
    registry = _registry_without_api_calls(tmp_path, "fake:Opaque")
    path = project.root / "buldoz.toml"
    path.write_text(path.read_text("utf-8").replace(f'fake = {{ path = "{REGISTRY}" }}',
                                                    f'fake = {{ path = "{registry}" }}'), "utf-8")
    doc = _show(project)
    coverage = doc["coverage"][BACKEND]
    assert coverage["level"] == "none"
    assert coverage["types"] == {"fake:Composite": "registry", "fake:Opaque": "none"}
    assert [u["type"] for u in coverage["unknown_types"]] == ["fake:Opaque"]
    assert {w["type"] for r in doc["requirements"] for w in r["why"]} == {"fake:Composite"}


# --------------------------------------------------------------------------- PM-12


def _req(action: str = "fake:GetTagged", resource: dict | None = None, *, address: str = "a", phase: str = "apply",
         conditions: list | None = None, contingent: bool = False, certainty: str = "possible",
         labels: list | None = None, backend: str = BACKEND, operation: str = "read") -> dict:
    return {"phase": phase, "backend": backend, "kind": "fake", "action": action,
            "resource": resource or {"any": True}, "conditions": conditions or [], "certainty": certainty,
            "contingent": contingent, "labels": labels or ["read"], "source": "provider",
            "why": [{"type": "fake:Tagged", "address": address, "operation": operation}]}


STACK_TAG = {"kind": "resource_tag", "key": "buldoz:stack", "values": ["dev"], "op": "equals"}
OWNER_TAG = {"kind": "resource_tag", "key": "buldoz:managed-by", "values": ["k3x9"], "op": "equals"}


def test_pm12_aggregation():
    pattern = {"pattern": "fake:1:Tagged/*"}
    # two addresses, the same action on one pattern: one requirement, two whys
    [one] = adapter.aggregate_permissions([_req(resource=pattern, address="b"), _req(resource=pattern, address="a")])
    assert [w["address"] for w in one["why"]] == ["a", "b"]

    # an exact selector covered by a pattern with a subset of its conditions: dropped, why moved
    narrow = _req(resource={"exact": "fake:1:Tagged/t-1"}, address="x", conditions=[STACK_TAG, OWNER_TAG])
    broad = _req(resource=pattern, address="y", conditions=[OWNER_TAG])
    [kept] = adapter.aggregate_permissions([narrow, broad])
    assert kept["resource"] == pattern and kept["conditions"] == [OWNER_TAG]
    assert [w["address"] for w in kept["why"]] == ["x", "y"]

    # a broader selector with MORE conditions does not absorb a narrower unconditioned one
    unconditioned = _req(resource={"exact": "fake:1:Tagged/t-1"}, address="x")
    conditioned = _req(resource=pattern, address="y", conditions=[STACK_TAG])
    assert len(adapter.aggregate_permissions([unconditioned, conditioned])) == 2

    # patterns: a broader pattern covers a narrower one, never the reverse; `any` covers all
    wide = _req(resource={"pattern": "fake:1:*"}, address="w")
    assert [r["resource"] for r in adapter.aggregate_permissions([_req(resource=pattern), wide])] == [
        {"pattern": "fake:1:*"}]
    assert len(adapter.aggregate_permissions([_req(resource={"pattern": "fake:1:Tag*/x"}),
                                              _req(resource={"pattern": "fake:1:*/y"})])) == 2
    assert adapter.aggregate_permissions([_req(resource=pattern), _req()])[0]["resource"] == {"any": True}

    # dedup: condition values in any order are one condition; certainty strongest, contingent only if all
    a = _req(conditions=[{**STACK_TAG, "values": ["dev", "qa"]}], contingent=True, certainty="possible")
    b = _req(conditions=[{**STACK_TAG, "values": ["qa", "dev"]}], contingent=False, certainty="always",
             labels=["list"], address="b")
    [merged] = adapter.aggregate_permissions([a, b])
    assert (merged["certainty"], merged["contingent"], merged["labels"]) == ("always", False, ["list", "read"])
    assert merged["conditions"][0]["values"] == ["dev", "qa"]

    # no cross-phase, no cross-backend merge; no action wildcard
    split = adapter.aggregate_permissions([_req(), _req(phase="observe"), _req(backend="fake.other"),
                                           _req(action="fake:GetTaggedLate")])
    assert len(split) == 4

    # contingent ones are kept and marked; exclude_contingent drops them
    reqs = [_req(contingent=True, operation="identify:recover", phase="observe"), _req(action="fake:CreateTagged",
                                                                                      labels=["write"])]
    assert [r["contingent"] for r in adapter.aggregate_permissions(reqs)] == [False, True]
    assert [r["action"] for r in adapter.aggregate_permissions(reqs, exclude_contingent=True)] == [
        "fake:CreateTagged"]

    # order: deterministic whatever the input order (byte-identical JCS)
    many = [narrow, broad, unconditioned, conditioned, wide, a, b, *reqs, _req(phase="observe", address="z"),
            _req(action="fake:ListTaggeds", phase="observe", address="q")]
    expected = adapter.canonicalize(adapter.aggregate_permissions(many))
    rng = random.Random(7)
    for _ in range(20):
        shuffled = list(many)
        rng.shuffle(shuffled)
        assert adapter.canonicalize(adapter.aggregate_permissions(shuffled)) == expected
    for perm in itertools.islice(itertools.permutations(many[:5]), 30):
        assert adapter.canonicalize(adapter.aggregate_permissions(list(perm))) == adapter.canonicalize(
            adapter.aggregate_permissions(many[:5]))

    # a write for a read-only phase is refused, never rendered (18 § Operations and phases)
    with pytest.raises(adapter.Rejected, match="permissions.phase_violation"):
        adapter.aggregate_permissions([_req(action="fake:CreateTagged", phase="observe", labels=["write"])])


# --------------------------------------------------------------------------- PM-18


def test_pm18_show_needs_no_credentials(project, control, tmp_path):
    material = {}
    extra = []
    for phase in ("resolve", "observe", "secrets", "apply"):
        material[phase] = f"PM18SECRET-{phase}-{tmp_path.name}"
        path = tmp_path / f"{phase}.json"
        path.write_text(json.dumps({"principal": f"fake:000000000001:role/pm-{phase}", "account": "000000000001",
                                    "access_key_id": f"PMAKID{phase.upper()}", "secret_key": material[phase],
                                    "session": f"{phase}-1"}))
        extra.append(f'[credentials."{BACKEND}".{phase}]\nsource = "file"\npath = "{path}"\n')
    _write_toml(project, "change.py", "\n" + "\n".join(extra))
    assert project.bdz("apply", "--yes", env=ENV).code == 0
    plan = project.bdz("plan", "--json", "-c", "v=2", env=ENV)
    assert plan.code == 0, plan.stderr
    plan_path = plan.event("plan")["plan_path"]
    since = max(c["seq"] for c in control.control("calls"))

    outputs = []
    for args in ((), ("--plan", plan_path), ("--format", "json"), ("--plan", plan_path, "--json")):
        result = project.bdz("permissions", "show", *args, env=ENV)
        assert result.code == 0, result.stderr
        outputs.append(result.stdout + result.stderr)
    # no cloud call at all: no WhoAmI, no list, no read (Describe is the provider's, not the cloud's)
    assert control.control("calls", since=since) == []
    for text in outputs:
        assert not any(secret in text for secret in material.values())


# --------------------------------------------------------------------------- PM-20


def test_pm20_store_requirements(project):
    _write_toml(project, "change.py")
    plan = project.bdz("plan", "--json", env=ENV)
    assert plan.code == 0, plan.stderr
    plan_path = plan.event("plan")["plan_path"]

    # SQLite: none
    assert {r["backend"] for r in _show(project, "--plan", plan_path)["requirements"]} == {BACKEND}

    # S3: state_read / state_write on the bucket and prefix, from the engine (no store call: plan mode)
    url = "s3://bdz-state/teams/shop?region=eu-west-3"
    doc = _show(project, "--plan", plan_path, "--store", url, "--backend", "store")
    store = [(r["phase"], r["action"], r["resource"], r["conditions"]) for r in doc["requirements"]]
    objects = {"pattern": "arn:aws:s3:::bdz-state/teams/shop/*"}
    assert store == [
        ("state_read", "s3:GetObject", objects, []),
        ("state_read", "s3:ListBucket", {"exact": "arn:aws:s3:::bdz-state"},
         [{"kind": "native", "key": "s3:prefix", "operator": "StringLike", "values": ["teams/shop/*"]}]),
        ("state_write", "s3:DeleteObject", objects, []),
        ("state_write", "s3:PutObject", objects, []),
    ]
    assert all((r["source"], r["kind"], r["backend"]) == ("engine", "aws", "store") for r in doc["requirements"])
    assert doc["coverage"] == {}
    read_only = _show(project, "--plan", plan_path, "--store", url, "--phase", "state_read")
    assert {r["action"] for r in read_only["requirements"]} == {"s3:GetObject", "s3:ListBucket"}
    text = project.bdz("permissions", "show", "--plan", plan_path, "--store", url, env=ENV)
    assert text.code == 0 and "backend store (aws, engine)" in text.stdout


# --------------------------------------------------------------------------- before `bdz state init` (M7.2)


def test_show_before_the_store_exists_and_from_an_ir_file(project, tmp_path):
    """Stack mode works before the store exists (no rows, no store made, a
    warning) and from a synthesized IR file (`--ir`: the program is not
    run)."""
    _write_toml(project, "change.py")
    store = Path(project.store_path)
    assert not store.exists()
    result = project.bdz("permissions", "show", "--json", env=ENV)
    assert result.code == 0, result.stderr + result.stdout
    assert not store.exists()  # read-only: no store made
    assert "does not exist yet" in result.stdout + result.stderr
    doc = result.event("permissions.requirements")
    assert {w["address"] for r in doc["requirements"] for w in r["why"] if w["operation"] not in ENGINE_OPS} == {
        "comp", "opaque"}
    if not EXTENSION_OFF:  # no store id: the conditions name the stack marker only
        keys = {c["key"] for r in doc["requirements"] for c in r["conditions"]}
        assert "buldoz:stack" in keys and "buldoz:managed-by" not in keys

    synth = project.bdz("synth", "--out", str(tmp_path / "ir.json"), env=ENV)
    assert synth.code == 0, synth.stderr
    for made in store.parent.glob("state.db*"):  # `bdz synth` made the store: back to none
        made.unlink()
    (project.root / "change.py").write_text("raise SystemExit('the program must not run')\n", "utf-8")
    from_ir = project.bdz("permissions", "show", "--json", "--ir", str(tmp_path / "ir.json"), env=ENV)
    assert from_ir.code == 0, from_ir.stderr + from_ir.stdout
    other = dict(from_ir.event("permissions.requirements"))
    assert other["requirements"] == doc["requirements"] and other["coverage"] == doc["coverage"]
