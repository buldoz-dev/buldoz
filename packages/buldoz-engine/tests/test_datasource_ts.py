"""The Deno form of user data sources (06 § User data sources ◆, F2): the
static check and the module-file resolution the synth host does before
running the engine's Deno worker. The worker itself runs in the conformance
suite (frontend/test_deno.py), with a real Deno and buldoz-javascript."""

from __future__ import annotations

import pytest

from buldoz_engine.synth import _check_data_source_ts, _RpcError

OK = b"""\
import * as b from "@buldoz-dev/buldoz";

export const officeCidrs = b.dataSource("officeCidrs", async ({ site }: { site: string }) => {
  return [site];
});
"""


def _check(text: bytes, name: str, tmp_path) -> None:
    path = tmp_path / "data.ts"
    path.write_bytes(text)
    _check_data_source_ts(path, text, name)


def test_registered_forms_pass(tmp_path):
    _check(OK, "data:officeCidrs", tmp_path)
    _check(b'export const x = dataSource("x", () => 1);\n', "data:x", tmp_path)
    _check(b'export const x: (a: unknown) => unknown = buldoz.dataSource("x", (a) => a);\n',
           "data:x", tmp_path)
    _check(b"export let x = b.dataSource('x', () => 1);\n", "data:x", tmp_path)


@pytest.mark.parametrize("text, name", [
    (b"export const x = (a) => a;\n", "data:x"),  # not a data source at all
    (b'const x = dataSource("x", () => 1);\n', "data:x"),  # not exported
    (b'export const y = dataSource("x", () => 1);\n', "data:y"),  # export and name differ
    (b'export const x = dataSource(name, () => 1);\n', "data:x"),  # no literal name
    (b'  export const x = dataSource("x", () => 1);\n', "data:x"),  # not top level
    (b'export function x() {}\n', "data:x"),  # a function declaration is not the registered form
])
def test_other_shapes_are_refused(text, name, tmp_path):
    with pytest.raises(_RpcError) as excinfo:
        _check(text, name, tmp_path)
    assert excinfo.value.code == "InvalidArgs" and "not a data source" in str(excinfo.value)
