<p align="center">
  <a href="https://buldoz.dev">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/buldoz-logo-dark.svg">
      <img src=".github/buldoz-logo.svg" alt="Buldoz" width="240">
    </picture>
  </a>
</p>

<p align="center"><a href="https://buldoz.dev">buldoz.dev</a></p>

# Buldoz

Fast infrastructure-as-code engine: Python (and, in progress, TypeScript) front-ends producing a JSON IR,
three-way diff, inventory-driven refresh, state rebuildable from cloud tags.

CLI: `buldoz` (alias `bdz`). License: Apache-2.0 (provider metadata derived
from MPL sources ships in a separate MPL package; vendored MPL-2.0 files —
the plugin protocol protos, recorded provider schemas in
`registry/upstream/tfplugin` — keep their licence and notices).

Status: Python prototype. Contracts in [docs/specs/m0](docs/specs/m0/README.md);
build order in [docs/plan/build-order.md](docs/plan/build-order.md): M0 and
every M1 step done, reconciler step M6.1 done.

## Development

Python 3.13 and [uv](https://docs.astral.sh/uv/). The Python packages the
engine builds on (the `buldoz` front-end, `buldoz-core`, `buldoz-provider`) live
in [buldoz-dev/buldoz-python](https://github.com/buldoz-dev/buldoz-python),
checked out next to this repository: the workspace takes them as path
dependencies (`../buldoz-python`), and CI checks out the commit pinned in
`BULDOZ_PYTHON_REV`.

```sh
git clone git@github.com:buldoz-dev/buldoz-python.git ../buldoz-python
git -C ../buldoz-python checkout "$(cat BULDOZ_PYTHON_REV)"
uv sync                                  # workspace + dev tools
uv run pytest -n auto --dist loadgroup   # unit tests (packages/*/tests) + conformance suite, in parallel
uv run pytest -m perf conformance/perf   # performance guard: serial, timings (docs/plan/perf.md)
uvx ruff check packages conformance bench
```

The suite runs in parallel with pytest-xdist: every test makes its own fake
cloud (a private socket), store (`tmp_path`, or a unique prefix in the S3
test bucket) and processes, so tests share nothing but the VersityGW server;
`uv run pytest` alone runs it serially. The `perf` tests are excluded from
the default run.

**Decision: contracts are canonical in buldoz; language repositories carry
copies.** The specs, JSON schemas, protos (`docs/specs/m0/proto`: ours and the
vendored tfplugin/go-plugin ones) and test vectors live here; buldoz-python
copies what it needs and generates its stubs from the copies, never pinning
or checking out this repository ([spec index](docs/specs/m0/README.md)).
`conformance/test_python_copies.py` fails when the copies of the pinned
commit no longer match. A contract change: change it here, sync it there
(`scripts/sync_contracts.py --from ../buldoz`), then bump `BULDOZ_PYTHON_REV`.
[buldoz-dev/buldoz-javascript](https://github.com/buldoz-dev/buldoz-javascript)
(the TypeScript front-end, under Deno) copies its contracts the same way
(`deno task sync --from ../buldoz`); ◆ this repository does not pin it: its
programs for the front-end cases and its Deno project-provider host run here
only when Deno and a checkout are at hand (`conformance/frontend/test_deno.py`,
`conformance/project/test_pp10_deno.py`, `BULDOZ_JAVASCRIPT`); CI runs the
engine's side against a stand-in `deno`.

| Path | What |
|---|---|
| `packages/buldoz-engine` | synth host, lock file, resolver, planner, observe, executor, the `buldoz`/`bdz` CLI |
| `packages/buldoz-store` | state store: interface, SQLite, S3, store-rpc harness |
| `packages/buldoz-fake` | fake cloud daemon and fake provider for the conformance suite |
| `packages/buldoz-registry` | registry build tool (layers, CloudFormation import) |
| `registry/upstream/cloudformation` | vendored CloudFormation schemas, input of the registry tool's tests |
| `conformance/` | the suite every implementation must pass; reaches code only via `adapter.py` |
| `conformance/fixtures/` | language-neutral test data (RFC 8785 vectors, IR cases, front-end cases) |
| `conformance/fixtures/frontend-cases` | what every front-end must produce: one scenario per case, expected IR or error code ([12 § A8](docs/specs/m0/12-frontend.md#a8-language-neutral-cases)) |
| `docs/specs/m0` | the contracts |
| `bench/` | benchmark harness, not shipped: `uv run python -m bench` ([docs/plan/perf.md](docs/plan/perf.md)) |

### Providers

Real providers live in their own repositories and test themselves against a
pinned commit of this one, plus nightly against `main`: the AWS provider is
`buldoz-dev/buldoz-aws`. This repository never depends on them. When a real
provider reveals a behaviour the engine must handle (an error path, a retry or
consistency pattern), the fake provider learns to reproduce it and an engine
test covers it here ([07 § Fake backend](docs/specs/m0/07-conformance.md#fake-backend)).

`conformance/aws_smoke` (one SQS queue on Floci: create, empty plan, update,
destroy) is for local runs only; it is skipped unless the provider is
installed. With `buldoz-aws` checked out beside this repository:

```sh
podman run -d --name buldoz-floci -p 127.0.0.1:19566:4566 docker.io/floci/floci:2.6.0
uv pip install --no-deps ../buldoz-aws/packages/buldoz-aws
BULDOZ_TEST_FLOCI_ENDPOINT=http://127.0.0.1:19566 uv run --no-sync pytest conformance/aws_smoke
```
