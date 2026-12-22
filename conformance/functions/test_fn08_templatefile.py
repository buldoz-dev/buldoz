"""FN-08 (20 § templatefile@1, build-order step FN6): Terraform's template
language over the text given.

- The syntax vectors (directives, strip markers, escapes, HCL expressions,
  catalog calls by Terraform names) render byte-identically: they are
  ``buldoz::templatefile@1``'s cases of the shared vectors, run by FN-07
  (test_fn07_catalog.py); here, that they cover what 20 lists.
- An unknown interpolated whole renders to an ``interp`` part: the plan
  holds the text around it with only the unknown named.
- An unknown under a directive, an operator or a call makes the whole
  result late-bound: an ``fn`` plan value the executor evaluates at apply;
  the next plan is empty.
- An unknown function name is an error naming it and the rule, at plan.
- A path never reaches the IR: the front-end reads the file at synth (the
  A8 case ``fn-templatefile``, conformance/frontend/test_cases.py).
"""

from __future__ import annotations

import pytest
from backend.conftest import control, fake_cloud  # noqa: F401 - fixtures
from engine.conftest import PROGRAMS, Engine
from planner.helpers import REGISTRIES, STORE_ID, check_schema, ir, node, ref

import adapter
from conftest import FIXTURES, load_json

TEMPLATEFILE = "buldoz::templatefile@1"
CASES = load_json(FIXTURES / "functions" / "vectors.json")["functions"][TEMPLATEFILE]
AT = {"file": "main.py", "line": 7, "column": 3}
SRC_ID = {"$t": "unknown", "from": {"address": "src", "path": ["Id"]}}


def fn(f, *args, origin=AT):
    return {"$t": "fn", "fn": f, "args": list(args), **({"origin": origin} if origin else {})}


def doc(*nodes):
    out = ir(*nodes)
    out["registries"]["buldoz"] = adapter.builtin_functions_root()
    return out


def plan(the_ir):
    artifact, _ = adapter.plan_counting_functions(the_ir, rows=[], registries=REGISTRIES, store_id=STORE_ID)
    return check_schema(artifact)


def after(artifact, address):
    [action] = [a for a in artifact["actions"] if a["address"] == address]
    return action["after"]


def payload(template, variables):
    """A node ``dst`` whose Payload is the template over ``variables``, next to ``src`` (Id: unknown at create)."""
    return doc(node("src", "Opaque", {"Payload": "p"}),
               node("dst", "Opaque", {"Payload": fn(TEMPLATEFILE, template, variables)}))


# --------------------------------------------------------------------------- the vectors


@pytest.mark.parametrize("needle", ["${", "%{ if", "%{ else", "%{ for", "~}", "{~", "$${", "%%{", "<<EOT", "<<-EOT",
                                    "[*]", ".*", "[for ", "{for ", "...", " ? ", "&&", "||", "!", "%{~"])
def test_fn08_the_vectors_cover_the_syntax(needle):
    rendered = [c for c in CASES if "result" in c and needle in c["args"][0]]
    assert rendered, f"no rendered vector uses {needle!r}"


def test_fn08_the_vectors_call_the_catalog_by_terraform_names():
    from buldoz_engine.templates import TEMPLATE_FUNCTIONS

    assert sorted(TEMPLATE_FUNCTIONS) == ["base64decode", "base64encode", "cidrhost", "cidrnetmask", "cidrsubnet",
                                          "formatdate", "jsondecode", "jsonencode", "md5", "sha1", "sha256",
                                          "timeadd", "yamldecode", "yamlencode"]  # 20's list: hmac has no TF name
    for name in TEMPLATE_FUNCTIONS:
        assert [c for c in CASES if "result" in c and f"{name}(" in c["args"][0]], name


def test_fn08_refusals_name_their_argument_and_are_deterministic():
    for case in (c for c in CASES if "error" in c):
        messages = set()
        for _ in range(2):
            with pytest.raises(adapter.Rejected) as refused:
                adapter.call_function(TEMPLATEFILE, case["args"])
            messages.add(str(refused.value))
        assert len(messages) == 1, case


# --------------------------------------------------------------------------- unknowns at plan


def test_fn08_an_unknown_interpolated_whole_is_an_interp_part():
    artifact = plan(payload("arn=${id}\nport=${port}\n%{ for n in names ~}\n- ${n}\n%{ endfor ~}\nmeta=${m.id}",
                            {"id": ref("src", "Id"), "port": 8080, "names": ["a", "b"], "m": {"id": ref("src", "Id")}}))
    assert after(artifact, "dst")["Payload"] == {"$t": "interp", "parts": [
        "arn=", SRC_ID, "\nport=8080\n- a\n- b\nmeta=", SRC_ID]}
    # the unknown is the Id itself: the plan names it, the function entry needs no embedding
    assert [u["value"] for u in artifact["unknowns"]] == [{"address": "src", "path": ["Id"]}]
    assert TEMPLATEFILE not in artifact["registry"]


def test_fn08_a_template_using_no_unknown_is_text():
    artifact = plan(payload("static ${port}", {"id": ref("src", "Id"), "port": 1}))
    assert after(artifact, "dst")["Payload"] == "static 1"


def test_fn08_a_lone_interpolation_of_an_unknown_is_that_value():
    artifact = plan(payload("${id}", {"id": ref("src", "Id")}))
    assert after(artifact, "dst")["Payload"] == {"$t": "interp", "parts": [SRC_ID]}


@pytest.mark.parametrize("template", [
    '%{ if id != "" }x%{ endif }',          # a directive's condition
    "%{ for c in id }x%{ endfor }",         # a directive's collection
    "${sha256(id)}",                        # a catalog call
    '${"pre-${id}"}',                       # a nested string template
    "${id.attr}",                           # a traversal into it
    "${c ? id : \"x\"}",                    # a conditional's result (types unify with the other branch)
    "${id == \"x\"}",                       # an operator
])
def test_fn08_an_unknown_used_otherwise_late_binds_the_call(template):
    artifact = plan(payload(template, {"id": ref("src", "Id"), "c": True}))
    value = after(artifact, "dst")["Payload"]
    assert value["$t"] == "fn" and value["fn"] == TEMPLATEFILE and value["origin"] == AT, value
    assert value["args"][1]["id"] == SRC_ID
    assert TEMPLATEFILE in artifact["registry"]  # embedded: the apply evaluates it from the plan alone


def test_fn08_an_unknown_function_name_is_plan_function():
    with pytest.raises(adapter.PlanRejected) as exc:
        plan(payload("${upper(name)}", {"name": "x"}))
    assert exc.value.codes == ["plan.function"]
    for part in (TEMPLATEFILE, "main.py:7", "dst", "Payload", "'upper'", "20 § templatefile@1", "jsonencode"):
        assert part in str(exc.value), str(exc.value)


def test_fn08_a_refusal_is_known_at_plan_whatever_the_unknowns():
    """A syntax error or a missing variable does not depend on the values
    known at apply: refused at plan, not late-bound."""
    for template, needle in (("${id", "unclosed template interpolation"), ("${id}${nope}", "no key 'nope'")):
        with pytest.raises(adapter.PlanRejected) as exc:
            plan(payload(template, {"id": ref("src", "Id")}))
        assert exc.value.codes == ["plan.function"] and needle in str(exc.value), str(exc.value)


# --------------------------------------------------------------------------- apply


@pytest.fixture
def engine(tmp_path, fake_cloud) -> Engine:  # noqa: F811 - fixture
    import shutil

    program_dir = tmp_path / "prog"
    shutil.copytree(PROGRAMS, program_dir, ignore=shutil.ignore_patterns("__pycache__"))
    return Engine(program_dir, tmp_path / "state.db", fake_cloud)


def test_fn08_both_shapes_apply_and_the_next_plan_is_empty(engine):
    planned = engine.run("functions.py", plan_only=True, case="template")
    assert planned["status"] == "planned", planned
    by_address = {a["address"]: a for a in planned["actions"]}
    assert by_address["whole"]["after"]["Payload"] == {"$t": "interp", "parts": ["id=", SRC_ID, " port=8080\n"]}
    assert by_address["directive"]["after"]["Payload"]["$t"] == "fn"

    result = engine.run("functions.py", case="template")
    assert result["status"] == "finished", result
    rows = engine.state(include_gone=False)
    src_id = rows["src"]["data"]["observed"]["Id"]
    assert src_id
    for address, want in (("whole", f"id={src_id} port=8080\n"), ("directive", f"ok:{src_id}")):
        data = rows[address]["data"]
        assert data["applied_inputs"]["Payload"] == data["observed"]["Payload"] == want, (address, data)
    again = engine.plan("functions.py", case="template")
    assert again["status"] == "planned" and again["actions"] == [], again
