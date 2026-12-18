# mcptemplate

A reusable Python framework for MCP servers that serve agents on your LAN or from Kubernetes.
**One codebase, two profiles.** Your tools are written once as *toolkits*. Whether they run as a
stdio subprocess, on a box on your network, or as a pod is decided purely by configuration.

Built on the official MCP Python SDK **2.x** (`MCPServer`, Streamable HTTP).

**Documentation:** [Building](docs/building.md) · [Extending](docs/extending.md) ·
[Monitoring](docs/monitoring.md) · [Extending monitoring](docs/extending-monitoring.md) ·
[Operations](docs/operations.md). Start at [docs/README.md](docs/README.md).

```
             ┌──────────────── mcptemplate process ──────────────┐
 agents ───▶ │ Metrics → IP allowlist + Bearer auth → Host check │
 (HTTP)      │        → MCPServer (Streamable HTTP, /mcp)        │
             │            ├── toolkit: system                    │
 agent ────▶ │            ├── toolkit: kv   (SQLite, CAS locks)  │
 (stdio)     │            └── toolkit: <yours>                   │
             │ /healthz  /readyz  (public)                       │
             │ OpenTelemetry ──▶ /metrics (Prometheus)           │
             │               └─▶ OTLP push (traces, metrics)     │
             └───────────────────────────────────────────────────┘
   local profile: mDNS advert, text logs, stateful sessions
   k8s profile:   JSON logs, stateless HTTP, tokens from a Secret, metrics on :9464
```

## Quick start (local / LAN)

```bash
pip install -e ".[lan]"                 # [lan] adds mDNS discovery
mcptemplate token --name planner --scopes read,write >  tokens.yaml
mcptemplate token --name ops     --scopes admin      >> tokens.yaml
# edit config/local.yaml: set allowed_hosts to this machine's LAN IP/name
mcptemplate serve --config config/local.yaml
```

From another machine: `mcptemplate discover` lists servers advertising `_mcp._tcp.local`.

Connect an agent (any MCP client that speaks Streamable HTTP, with an `Authorization: Bearer` header):

```python
import httpx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

http = httpx.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"})
async with Client(streamable_http_client("http://192.168.1.20:8765/mcp", http_client=http)) as c:
    await c.call_tool("kv_put", {"key": "task/42", "value": {"status": "done"}})
```

For a single desktop agent on the same machine, skip HTTP entirely: `mcptemplate serve --stdio`
(no auth needed: the client launched the process, so it's trusted).

## Kubernetes

```bash
docker build -t registry.example.lan/mcptemplate:0.1.0 . && docker push registry.example.lan/mcptemplate:0.1.0
mcptemplate token --name planner > tokens.yaml
kubectl create namespace mcp
kubectl -n mcp create secret generic mcptemplate-tokens --from-file=tokens.yaml
kubectl apply -f deploy/k8s/mcptemplate.yaml   # edit image + Ingress host first
```

In-cluster agents use `http://mcptemplate.mcp.svc:8765/mcp`; LAN agents use the Ingress host.
The manifest runs non-root with a read-only root filesystem, has liveness/readiness probes,
Prometheus annotations, and the Ingress has buffering off for streamed responses.

**Scaling:** HTTP is already stateless in the k8s profile, so the server scales horizontally.
The thing pinning `replicas: 1` is the `kv` toolkit's SQLite file. Implement the `KVBackend`
protocol on Redis/Postgres to lift it.

## Writing a toolkit

```python
from mcptemplate import Toolkit, ToolkitContext, current_principal, requires_scope
from mcp.server.mcpserver.exceptions import ToolError

class WeatherToolkit(Toolkit):
    name = "weather"
    description = "Forecasts from the backyard station"

    def register(self, mcp, ctx: ToolkitContext):
        station = ctx.options["station_url"]          # from config
        @mcp.tool()
        @requires_scope("read")                      # under @mcp.tool()
        async def forecast(hours: int = 12) -> dict:
            """Forecast for the next N hours."""     # docstring = what the agent sees
            if hours > 72:
                raise ToolError("max 72 hours")      # message is shown to the agent
            ...

    async def ready(self) -> bool:                   # feeds /readyz
        return True
```

Enable it by import path (no packaging needed):

```yaml
toolkits:
  - name: my_pkg.weather:WeatherToolkit
    options: {station_url: http://192.168.1.50}
```

Or ship it as a plugin via an entry point in the `mcptemplate.toolkits` group, then refer to it
by name. A toolkit also gets `ctx.data_dir` (private, persistent), `ctx.logger`, and an
optional `lifespan()` hook for connection pools. The full walkthrough is in
[docs/extending.md](docs/extending.md), built around the tested `examples/uptime_toolkit.py`.

## Observability (OpenTelemetry + Prometheus)

Built on OpenTelemetry, so the same signals go to **Prometheus** (pull) and/or any **OTLP**
backend (push: an OTel Collector, Tempo, Jaeger, Grafana Cloud...). Nothing to add in toolkits.

**Metrics** (as Prometheus sees them):

| Metric | Type | Labels |
|---|---|---|
| `mcp_server_operation_duration_seconds` | histogram | `mcp_method_name`, `gen_ai_tool_name`, `error_type`, `mcp_client_principal` |
| `http_server_request_duration_seconds` | histogram | method, `http_response_status_code`, ... |
| `mcptemplate_auth_failures_total` | counter | `reason` (`missing_token`, `invalid_token`, `ip_not_allowed`) |
| `mcptemplate_kv_keys` | gauge | `namespace_kind` (example of a toolkit-defined metric) |
| `target_info` | info | `service_name`, `service_version`, `service_instance_id` (pod), `deployment_environment_name` |

`error_type` is `tool_error` when a tool fails, or the JSON-RPC code for protocol errors, so the
error rate per tool is one query. Set `observability.include_principal: false` if you have many agents.

**Traces:** an HTTP server span per request, plus an MCP span per message created by the MCP SDK
itself (`tools/call kv_put`, with `gen_ai.tool.name`). An agent's trace carries through: via MCP
`_meta` from instrumented SDK clients, or the `traceparent` HTTP header otherwise. A tool call
shows up inside the agent's own trace in Jaeger or Tempo.

**Where metrics are served:** `local` profile: `GET /metrics` on the main port. `k8s` profile:
a separate port **9464**, so the Ingress never exposes it.

```yaml
observability:
  traces_sample_ratio: 1.0
  include_principal: true
  prometheus: {enabled: true, port: 9464}         # omit port to serve on the main port
  otlp:
    endpoint: http://otel-collector.observability.svc:4318   # OTLP/HTTP base URL
    headers: {x-scope-orgid: homelab}             # e.g. Mimir/Tempo tenant
    traces: true
    metrics: false                                # Prometheus usually covers metrics
```

The standard `OTEL_EXPORTER_OTLP_*` environment variables work too, if you'd rather not put the
endpoint in config.

**In Kubernetes:** the Deployment has Prometheus scrape annotations on 9464. If you run the
Prometheus Operator (kube-prometheus-stack), also apply `deploy/k8s/monitoring.yaml`, a
`ServiceMonitor` plus a `PrometheusRule` with four alerts: target down, a tool's error rate
above 20%, a tool's p95 latency above 5s, and sustained auth failures. The rules live in
`deploy/observability/alerts.yml`, have promtool unit tests (`alerts_test.yml`), and CI checks both.

**Grafana dashboard:** `deploy/observability/grafana/mcptemplate-dashboard.json` (uid `mcptemplate-overview`)

| Row | Panels |
|---|---|
| Overview | instances up, version, uptime, tool calls/s, tool error rate, tool p95, auth failures/s, KV keys |
| Tools | calls/s by tool, error rate by tool, p50/p95/p99, p95 by tool, latency heatmap, per-tool summary table |
| Agents | calls/s by agent, failed calls by agent → tool (permission denials show up here) |
| Protocol, HTTP & auth | MCP requests by method, HTTP by status code, auth failures by reason, HTTP p95, open requests |
| Process & storage | memory, CPU, file descriptors, KV keys by namespace |

Filters: data source, job, instance, tool, agent. Restarts are marked as annotations. The
thresholds match the alert rules.

* **kube-prometheus-stack:** `kubectl apply -f deploy/k8s/grafana-dashboard.yaml`. Grafana's sidecar
  loads ConfigMaps labelled `grafana_dashboard: "1"` (set `grafana.sidecar.dashboards.searchNamespace: ALL`
  if it only watches its own namespace).
* **Any other Grafana:** Dashboards → New → Import → upload the JSON, then pick your Prometheus.
* **Editing:** change it in Grafana, export the JSON over the file, run `scripts/gen_monitoring.py`.
  CI's `scripts/check_dashboard.py` then verifies every query parses and returns data against
  the metrics a live mcptemplate exports, so a renamed metric breaks CI instead of the dashboard.

**Try it locally:** `docker compose -f deploy/observability/docker-compose.yml up --build` starts
mcptemplate, Prometheus (:9090), Jaeger (:16686) and Grafana (:3000), with the dashboard and both data
sources provisioned.

**Toolkit metrics:** every toolkit gets `ctx.meter` and `ctx.tracer`:

```python
def register(self, mcp, ctx):
    fetches = ctx.meter.create_counter("weather.fetches", unit="{fetch}")
    @mcp.tool()
    async def forecast(hours: int = 12) -> dict:
        with ctx.tracer.start_as_current_span("weather.station.fetch"):
            fetches.add(1, {"station": "backyard"})
            ...
```

## Configuration

Precedence: **env vars > YAML file > profile defaults.** Env uses `MCPTEMPLATE_` plus `__` for
nesting, e.g. `MCPTEMPLATE_HTTP__PORT=9000`. `mcptemplate config --config x.yaml` prints the
effective config with secrets masked.

| Setting | local | k8s |
|---|---|---|
| `log_format` | text | json |
| `http.stateless` | false | true |
| `discovery.enabled` | true | false |
| `data_dir` | ./data | /data |
| `auth.tokens_file` | (set it) | /etc/mcptemplate/tokens.yaml |
| `observability.prometheus.port` | (main port) | 9464 |

## Security model

* **Bearer tokens** per agent, each with scopes: `read`, `write`, `admin` (implies all), or your
  own names. Compared in constant time and never logged.
* **IP allowlist** (`auth.allowed_networks`) as a second fence on the LAN.
* **Host-header allowlist** (`http.allowed_hosts`) blocks DNS-rebinding attacks from browsers.
  Only port wildcards are supported (`host:*`). The server warns if you bind `0.0.0.0` without it.
* Identity is carried in the SDK's own `AccessToken`, so moving to OAuth/JWT (e.g. an
  in-cluster IdP via the SDK's `TokenVerifier`) only changes `auth.py`, never your toolkits.
* Plain HTTP is fine on a trusted home LAN. Anywhere else, terminate TLS at the Ingress or a reverse proxy.

## Development

```bash
pip install -e ".[dev,lan]" && pytest     # 29 tests: tools, live HTTP stack, metrics, traces, tutorial toolkit
docker build -t mcptemplate:dev . && scripts/smoke_test.sh mcptemplate:dev
```

## CI/CD (GitHub Actions)

`.github/workflows/ci.yml` runs on every push and pull request:

1. **test**: pytest on Python 3.11, 3.12 and 3.13, plus a CLI sanity check. JUnit results are uploaded as artifacts.
   **Alerts and dashboard** runs alongside: promtool lint plus alert unit tests, dashboard query validation, and a check that the generated k8s manifests are in sync.
2. **container** (after tests pass): builds the image, then runs `scripts/smoke_test.sh` against it the way
   k8s will run it (k8s profile, non-root, read-only root filesystem, runtime-supplied token). It checks the
   probes, the 401 without a token, a real MCP `initialize` with one, and that metrics are on :9464 and not the main port.
3. **publish** (main branch and `v*` tags only, never PRs): multi-arch `linux/amd64` + `linux/arm64` image
   with SBOM and provenance, pushed to `ghcr.io/<owner>/<repo>` and tagged `main`, `latest`, `sha-abc1234`,
   and `1.2.3` / `1.2` for a `v1.2.3` tag.

No secrets to configure: pushing uses the built-in `GITHUB_TOKEN`. GHCR packages start private. To let your
cluster pull, make the package public or create an image pull secret with a PAT that has `read:packages`.
Then point `deploy/k8s/mcptemplate.yaml` at `ghcr.io/<owner>/<repo>:<tag>`.

`.github/dependabot.yml` opens weekly update PRs for actions, Python deps and the base image. CI runs on
each one, so an MCP SDK change that breaks something shows up before you merge it.
