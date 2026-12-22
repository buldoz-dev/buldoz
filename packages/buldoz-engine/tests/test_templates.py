"""templatefile@1's renderer (buldoz_engine.templates): what the shared
vectors (Terraform-rendered, FN-07/FN-08) cannot show — partial rendering
over plan values, the parse cache, errors at depth."""

from __future__ import annotations

import pytest

from buldoz_engine.templates import NeedsApply, TemplateError, render, render_partial

UNKNOWN = {"$t": "unknown", "from": {"address": "a", "path": ["Id"]}}


def test_partial_splices_an_interp_value_and_keeps_late_values_as_parts():
    late = {"$t": "fn", "fn": "buldoz::sha256@1", "args": [UNKNOWN]}
    cel = {"$t": "cel", "src": "x + 'y'", "env": {"x": UNKNOWN}}
    parts = render_partial("a=${a} b=${b} c=${c} d=${d}", {
        "a": {"$t": "interp", "parts": ["arn:", UNKNOWN, ":x"]}, "b": late, "c": cel,
        "d": "data"})
    assert parts == ["a=arn:", UNKNOWN, ":x b=", late, " c=", cel, " d=data"]


def test_partial_unwraps_lit_values():
    assert render_partial("${x.k}", {"x": {"$t": "lit", "v": {"k": "v"}}, "y": UNKNOWN}) == ["v"]


@pytest.mark.parametrize("template", ["${true && u}", "${u ? 1 : 2}", "${u.k}", "a${u == 1}"])
def test_partial_needs_apply_wherever_the_value_matters(template):
    with pytest.raises(NeedsApply):
        render_partial(template, {"u": UNKNOWN})


def test_a_controlling_operand_decides_over_an_unknown():
    assert render_partial("${true || u}", {"u": UNKNOWN}) == ["true"]
    assert render_partial("${u || true}", {"u": UNKNOWN}) == ["true"]
    assert render_partial("${false && u}", {"u": UNKNOWN}) == ["false"]


def test_an_expression_resolving_to_the_unknown_itself_is_a_part():
    """Whatever path reaches it — an index, a for directive's variable — an
    interpolation whose value is the unknown renders as that part."""
    assert render_partial("${[u][0]}x", {"u": UNKNOWN}) == [UNKNOWN, "x"]
    assert render_partial("%{ for x in [u, u] }${x};%{ endfor }", {"u": UNKNOWN}) == [UNKNOWN, ";", UNKNOWN, ";"]


def test_an_error_beside_an_unknown_waits_for_apply():
    """``u || xs[9]``: the unknown may be true at apply, which makes the
    other operand's error irrelevant (HCL): nothing is refused at plan."""
    with pytest.raises(NeedsApply):
        render_partial("${u || xs[9]}", {"u": UNKNOWN, "xs": []})
    with pytest.raises(TemplateError, match="invalid index"):
        render("${b || xs[9]}", {"b": False, "xs": []})


def test_partial_refuses_what_render_refuses():
    for template, variables in (("${", {}), ("${x}", {}), ("${x}", {"x": None, "bad name": 1})):
        with pytest.raises(TemplateError):
            render_partial(template, variables)


def test_render_is_deterministic_through_the_parse_cache():
    first = render("%{ for k, v in m }${k}=${v},%{ endfor }", {"m": {"b": 2, "a": 1}})
    assert first == render("%{ for k, v in m }${k}=${v},%{ endfor }", {"m": {"a": 1, "b": 2}}) == "a=1,b=2,"


def test_messages_name_the_argument_and_the_position():
    with pytest.raises(TemplateError, match=r"^template:2:6: call to unknown function 'nope'"):
        render("ok\nab ${nope(1)}", {})
    with pytest.raises(TemplateError, match=r"^vars: the vars object has no key 'x', referenced at template:1:3$"):
        render("${x}", {})
