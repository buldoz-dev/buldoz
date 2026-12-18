"""interp_text: one stringification of interp parts for plan, apply and remote
reads (review of 12-18, finding 6; EN-50 end to end)."""

from buldoz_engine.knowledge import interp_text


def test_strings_as_they_are_other_values_as_json():
    parts = ["a=", True, ",", None, ",", [1, "x"], ",", {"k": "é"}, ",", 1.5, ",", 7, ",", "é"]
    assert interp_text(parts) == 'a=true,null,[1, "x"],{"k": "\\u00e9"},1.5,7,é'


def test_no_parts():
    assert interp_text([]) == ""
