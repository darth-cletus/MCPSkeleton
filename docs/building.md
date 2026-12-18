# Building

## Requirements

* Python 3.11 or newer (CI tests 3.11, 3.12 and 3.13)
* Docker, for container builds and the local observability sandbox
* Optional: `promtool` (ships with Prometheus) to run the alert and dashboard checks locally

## Development setup

```bash
git clone <your repo> mcptemplate && cd mcptemplate
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,lan]"     # dev = pytest/httpx, lan = zeroconf for mDNS discovery
mcptemplate toolkits               # sanity check: lists system, kv
```

Run a server against the example config:

```bash
mcptemplate token --name me --scopes admin > tokens.yaml
mcptemplate serve --config config/local.yaml          # HTTP on :8765, /mcp
mcptemplate serve --stdio                              # or: stdio, for a local agent that launches it
mcptemplate config --config config/local.yaml          # print the effective config (secrets masked)
```

## Tests

```bash
pytest                       # everything (~7s)
pytest tests/test_http.py    # one file
pytest -k kv                 # by name
```

| File | Covers |
|---|---|
| `test_tools.py` | tools in-process (no network): kv semantics, TTLs, persistence, custom toolkits |
| `test_http.py` | the real HTTP stack under uvicorn: auth, scopes, IP allowlist, Host checks, probes |
| `test_config.py` | profiles, precedence, token files, secrets staying masked |
| `test_observability.py` | Prometheus output, metric labels, spans, trace propagation, metrics port |
| `test_example_uptime.py` | the tutorial toolkit, and a template for testing your own |

Two fixtures in `tests/conftest.py` do most of the work:

* `settings`: a `Settings` with three tokens (`reader`, `writer`, `ops`) and a temporary data dir.
* `live_server`: runs the full ASGI app under uvicorn on a free port and yields its base URL.

Telemetry providers are process-global, so `conftest.py` installs them once with an in-memory
span exporter. Use the `spans` fixture to assert on spans.

## Container image

```bash
docker build -t mcptemplate:dev .
scripts/smoke_test.sh mcptemplate:dev
```

The `Dockerfile` is two-stage: it builds a wheel, then installs it into `python:3.13-slim`. The
image runs as UID 10001, exposes 8765 (MCP) and 9464 (metrics), and defaults to
`serve --profile k8s --config /etc/mcptemplate/config.yaml`. Override the arguments to run
something else, e.g. `docker run mcptemplate:dev --profile k8s` (no config file).

`scripts/smoke_test.sh` runs the image the way Kubernetes does (read-only root filesystem, all
capabilities dropped, token supplied through `MCPTEMPLATE_AUTH__TOKENS`). It checks:

1. `/healthz` and `/readyz`
2. `/mcp` refuses requests without a token (401)
3. an MCP `initialize` succeeds with a token
4. metrics are served on 9464, not on the main port
5. the process runs as non-root

Set `PORT` / `METRICS_PORT` to change the host ports, or `KEEP_LOGS=1` to print container logs.

## CI/CD

`.github/workflows/ci.yml` runs on pushes to `main`, on `v*` tags, on pull requests, and on demand.

```
test (3.11, 3.12, 3.13) ──┐
                          ├──▶ container: build → smoke test → [push multi-arch to GHCR]
alerts and dashboard ─────┘
```

| Job | What it does |
|---|---|
| **test** | pytest on each Python version, a CLI check, JUnit XML uploaded as artifacts |
| **alerts and dashboard** | generated manifests are in sync (`gen_monitoring.py --check`), promtool lint + alert unit tests, dashboard queries validated against live metrics (`check_dashboard.py`) |
| **container** | builds amd64 and runs the smoke test; then, except on pull requests, builds `linux/amd64` + `linux/arm64` with SBOM and provenance and pushes to `ghcr.io/<owner>/<repo>` |

Image tags:

| Trigger | Tags |
|---|---|
| push to `main` | `main`, `latest`, `sha-<short>` |
| tag `v1.4.2` | `1.4.2`, `1.4`, `sha-<short>` |
| pull request | built and tested, never pushed |

No secrets are needed: pushing uses the workflow's `GITHUB_TOKEN`. New GHCR packages are
private. Make the package public, or give your cluster an image pull secret (see
[Operations](operations.md#pulling-from-ghcr)).

**Dependabot** (`.github/dependabot.yml`) opens weekly PRs for GitHub Actions (grouped), pip
dependencies and the Docker base image. Each PR runs the full pipeline. The MCP Python SDK
marks some 2.x interfaces (notably middleware) as provisional, so read SDK bump PRs closely.

## Releasing

1. Bump `version` in `pyproject.toml` and `__version__` in `src/mcptemplate/__init__.py`.
   The version shows up in `target_info` and on the dashboard's *Version* panel.
2. Merge to `main` and confirm CI is green.
3. Tag and push: `git tag v0.2.0 && git push origin v0.2.0`.
4. CI publishes `ghcr.io/<owner>/<repo>:0.2.0` and `:0.2`.
5. Point `deploy/k8s/mcptemplate.yaml` at the new tag and roll it out (see [Operations](operations.md#upgrades)).

## Regenerated files

Two Kubernetes manifests are generated, so their sources stay single:

| Generated | Source |
|---|---|
| `deploy/k8s/monitoring.yaml` | `deploy/observability/alerts.yml` |
| `deploy/k8s/grafana-dashboard.yaml` | `deploy/observability/grafana/mcptemplate-dashboard.json` |

After editing a source, run `python scripts/gen_monitoring.py`. CI fails if you forget.
