# Buldoz

Fast infrastructure-as-code engine: Python front-end producing a JSON IR,
three-way diff, inventory-driven refresh, state rebuildable from cloud tags.

CLI: `buldoz` (alias `bdz`). License: Apache-2.0 (provider metadata derived
from MPL sources ships in a separate MPL package).

Status: M0 — contracts frozen in [docs/specs/m0](docs/specs/m0/README.md);
build order in [docs/plan/build-order.md](docs/plan/build-order.md) (step 1 done).

## Development

Python 3.13 and [uv](https://docs.astral.sh/uv/):

```sh
uv sync                 # workspace + dev tools
uv run pytest           # unit tests (packages/*/tests) + conformance suite
uvx ruff check packages conformance
```

| Path | What |
|---|---|
| `packages/buldoz-core` | canonical JSON (RFC 8785), hashing, IR validation, registry bundles |
| `packages/buldoz-store` | state store: interface, SQLite, S3, store-rpc harness |
| `packages/buldoz-plugin` | go-plugin client/server, tfplugin5/6 + extension stubs, provider installer, contract kit |
| `packages/buldoz-fake` | fake cloud daemon and fake provider for the conformance suite |
| `conformance/` | the suite every implementation must pass; reaches code only via `adapter.py` |
| `conformance/fixtures/` | language-neutral test data (RFC 8785 vectors, IR cases) |
| `docs/specs/m0` | the contracts |
