# Multicloud probe (throwaway evidence)

Scripts, overlays and results behind `docs/plan/multicloud-probe.md`. They
are not wired into CI and have no tests: they were run once on 2026-12-19,
by hand, against local emulators. `recordings/` (provider schemas, tens of MB)
and `out/` (bundles, CLI working directories, logs) are not committed.

## Emulators (podman, loopback only)

| Container | Image | Port | Notes |
|---|---|---|---|
| bdz-mc-gcp | `docker.io/floci/floci-gcp:0.16.0` | 19588→4588 | `FLOCI_GCP_SERVICES_COMPUTE_REGIONS=europe-west1,us-central1` |
| bdz-mc-az | `docker.io/floci/floci-az:0.20.0` | 19577→4577 | `FLOCI_AZ_TLS_ENABLED=true` (azurerm insists on https); CA from `/_floci/tls-cert` appended to the system bundle in `out/ca-bundle.pem` |
| bdz-mc-k3s | `docker.io/rancher/k3s:v1.34.2-k3s1` | 16443→6443 | `--privileged`, `server --disable-agent --disable=traefik,metrics-server,servicelb,coredns,local-storage --tls-san=127.0.0.1` (rootless podman: no cpuset cgroup, so control plane only, no pods run); kubeconfig copied to `/tmp/mc-probe/kubeconfig` |
| bdz-mc-pg | `docker.io/library/postgres:17-alpine` | 15432→5432 | `POSTGRES_PASSWORD=probe-not-secret` |

GitHub ran read-only against `buldoz-dev/buldoz` with
`GITHUB_TOKEN="$(gh auth token)"` in the environment (never printed).

## Run order

```sh
uv run python probes/multicloud/install.py google 8.12.0        # install + schema timings → results/install-*.json
uv run python probes/multicloud/install.py azurerm 5.16.0
uv run python probes/multicloud/install.py kubernetes 3.6.0
uv run python probes/multicloud/install.py postgresql 1.27.0 --tofu   # third-party key from the registry
uv run python probes/multicloud/install.py github 6.13.0 --tofu
uv run python probes/multicloud/schemas.py                      # per-type schema facts → results/schemas.json
uv run python probes/multicloud/build.py [--full]               # importer + curated layer → overlays/*.json
uv run python probes/multicloud/lifecycle.py gcp|azure|k8s|pg|github   # BackendClient-level lifecycle
uv run python probes/multicloud/cli.py gcp|azure                # full `bdz` run: plan/apply/drift/rebuild/destroy
```

`results/lifecycle-gcp-identity-id.json` and `lifecycle-pg-identity-id.json`
are earlier runs with the importer's default identity (`id`), renamed before
the rerun with natural identities. `PROBE_OVERLAY=<file in overlays/>` swaps
the overlay, `--only <type>` runs one case, `PROBE_TRACE=1` prints
tracebacks.
