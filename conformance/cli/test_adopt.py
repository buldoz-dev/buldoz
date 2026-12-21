"""#40 through the CLI: an adopt's diff in `bdz plan`, `--strict` refusing an
adopted object that differs (exit 3), and an export of a value the adopt
read known at plan."""

from __future__ import annotations

INSTANCE = {"partition": "fake", "account": "000000000001", "region": "eu-west-3"}


def test_adopt_diff_strict_and_known_values(project, control):
    obj = control.control("create", instance=INSTANCE, type="fake:Tagged", properties={"Name": "legacy-t", "Size": 5})
    project.write_toml(entry="adopt.py")
    args = ("-c", f"legacy_id={obj['identifier']['Id']}")
    shown = project.bdz("plan", *args)
    assert shown.code == 0, shown.stderr
    lines = shown.stdout.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("  < adopt") and " legacy " in line)
    assert "      size: 5 → 2" in lines[at:at + 4]
    assert f"  export legacy_arn: added = {obj['properties']['Arn']}" in lines  # not "known after apply"
    strict = project.bdz("plan", "--strict", "--json", *args)
    assert strict.code == 3
    [finding] = strict.event("plan")["summary"]["strict_findings"]
    assert finding["kind"] == "adopt_differs" and finding["address"] == "legacy"
    # the object already matches (the markers apart): a strict adopt passes
    matching = project.bdz("plan", "--strict", *args, "-c", "size=5")
    assert matching.code == 0, matching.stderr
    assert "the object matches the program" in matching.stdout
