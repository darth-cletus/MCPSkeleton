# Monitoring

mcptemplate is instrumented with **OpenTelemetry**. The same signals can be **pulled** by
Prometheus and/or **pushed** over OTLP to an OpenTelemetry Collector, Tempo, Jaeger, Grafana
Cloud or similar. Toolkits get MCP-level metrics and traces without writing any code.

* [Endpoints](#endpoints)
* [Metrics reference](#metrics-reference)
* [Traces](#traces)
* [Logs](#logs)
* [Configuration](#configuration)
* [Collecting with Prometheus](#collecting-with-prometheus)
* [Pushing over OTLP](#pushing-over-otlp)
* [Grafana dashboard](#grafana-dashboard)
* [Alerts and runbooks](#alerts-and-runbooks)
* [Useful queries](#useful-queries)
* [Local sandbox](#local-sandbox)

## Endpoints

| Path | Port (local / k8s) | Auth | Purpose |
|---|---|---|---|
| `/healthz` | main / main | none | liveness: the process is serving HTTP. Always `ok`. |
| `/readyz` | main / main | none | readiness: `{"ready": bool, "checks": {toolkit: bool}}`, 503 if any toolkit isn't ready |
| `/metrics` | main / **9464** | none | Prometheus exposition format |
| `/mcp` | main / main | bearer token | the MCP endpoint |

In the `k8s` profile, metrics have their own port so the Ingress (which routes `/` on the main
port) never exposes them. In the `local` profile `/metrics` is on the main port and needs no
token. That's convenient on a trusted LAN. If the box is reachable from untrusted networks, set
`observability.prometheus.port` and firewall it.

## Metrics reference

OpenTelemetry names are converted to Prometheus style: dots become underscores, the unit
becomes a suffix (`_seconds`, `_bytes`), and counters gain `_total`. Every series also carries
`job` and `instance` (added by Prometheus) and `otel_scope_name` (which component created it).

### MCP

| Metric | Type | Labels |
|---|---|---|
| `mcp_server_operation_duration_seconds` | histogram | `mcp_method_name`, `gen_ai_tool_name`, `gen_ai_prompt_name`, `mcp_client_principal`, `error_type` |

One observation per MCP request (notifications excluded). Buckets: 1ms to 120s.

* `mcp_method_name`: `tools/call`, `tools/list`, `resources/read`, `prompts/get`, and the
  handshake (`server/discover` from 2.x clients, `initialize` from older ones).
* `gen_ai_tool_name`: set for `tools/call`. Empty otherwise.
* `mcp_client_principal`: the token's `name`, or `local` with auth off / stdio. Remove it
  with `observability.include_principal: false`.
* `error_type`: empty on success. `tool_error` if the tool failed (including permission denials
  from `requires_scope` and every `ToolError`). For protocol-level failures outside a tool, the
  JSON-RPC error code, or the exception class name.

### HTTP (OpenTelemetry ASGI instrumentation, stable semantic conventions)

| Metric | Type | Labels |
|---|---|---|
| `http_server_request_duration_seconds` | histogram | `http_request_method`, `http_response_status_code`, `url_scheme`, `network_protocol_version` |
| `http_server_active_requests` | gauge | `http_request_method`, `url_scheme` |
| `http_server_request_body_size_bytes` / `http_server_response_body_size_bytes` | histogram | as above |

`/healthz`, `/readyz` and `/metrics` are excluded, so kubelet probes and scrapes don't add noise.
Streaming `GET` requests (server-sent events) stay open while an agent is connected, so they
inflate GET durations and `active_requests`. That's expected.

Status codes to recognize: **401** no or invalid token, **403** client IP not in
`auth.allowed_networks` (or a rejected `Origin`), **421** `Host` header not in `http.allowed_hosts`.

### mcptemplate

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `mcptemplate_auth_failures_total` | counter | `reason`: `missing_token`, `invalid_token`, `ip_not_allowed` | requests refused before reaching MCP |
| `mcptemplate_kv_keys` | gauge | `namespace_kind`: `shared`, `private` | live keys in the kv store |

### Process and runtime (prometheus_client default collectors)

`process_resident_memory_bytes`, `process_virtual_memory_bytes`, `process_cpu_seconds_total`,
`process_open_fds`, `process_max_fds`, `process_start_time_seconds`, `python_gc_*`, `python_info`.

### Identity: `target_info`

One series per instance with the OpenTelemetry resource: `service_name` (config `name`, or
`observability.service_name`), `service_version`, `service_instance_id` (pod name or hostname),
`deployment_environment_name` (profile), `k8s_namespace_name`, and anything in
`observability.resource_attributes`. Join on it to add these labels to other series:

```promql
sum by (service_version) (rate(mcp_server_operation_duration_seconds_count[5m])
  * on (job, instance) group_left (service_version) target_info)
```

### Toolkit metrics

Toolkits add their own through `ctx.meter`. For example, the tutorial toolkit emits
`uptime_check_duration_seconds` and `uptime_checks_total`. See
[Extending monitoring](extending-monitoring.md).

## Traces

Spans are only exported when a trace exporter is configured ([OTLP](#pushing-over-otlp)).
Otherwise they cost nearly nothing.

| Span | Kind | Created by | Key attributes |
|---|---|---|---|
| `POST`, `GET`, `DELETE` ... | SERVER | ASGI instrumentation | `http.request.method`, `http.response.status_code`, `url.path` |
| `tools/call <tool>`, `tools/list`, `prompts/get <name>`, ... | SERVER | MCP SDK | `mcp.method.name`, `gen_ai.tool.name`, `gen_ai.operation.name=execute_tool`, `jsonrpc.request.id`, `error.type` |
| anything your toolkit creates | INTERNAL | `ctx.tracer` | yours (e.g. `uptime.probe` with `uptime.target`) |

**Propagation:** an agent's call becomes part of the agent's own trace.

* Instrumented MCP SDK clients put W3C trace context in the request's `_meta`. It takes priority.
* Otherwise the MCP span nests under the HTTP span, which continues any incoming
  `traceparent` header.

**Sampling:** `observability.traces_sample_ratio` (0 to 1) with parent-based sampling: if the
caller's trace is sampled, so is the server's part of it.

## Logs

Logs go to **stderr** (stdout is the protocol channel under stdio). The `local` profile prints
readable text. The `k8s` profile prints one JSON object per line:

```json
{"ts": "2026-12-18T05:20:57.626Z", "level": "INFO", "logger": "mcptemplate.app", "msg": "mcptemplate 'cluster-mcp' up: profile=k8s toolkits=['system', 'kv']"}
```

Fields: `ts` (UTC), `level`, `logger`, `msg`, and `exc` (traceback) for errors. Notable loggers:
`mcptemplate.app` (startup), `mcptemplate.auth`, `mcptemplate.telemetry`, `mcptemplate.toolkit.<name>`,
`uvicorn.access` (one line per HTTP request), `mcp.*` (SDK). Set `log_level` (or
`MCPTEMPLATE_LOG_LEVEL=DEBUG`) to change verbosity. Ship logs with your usual collector (Grafana
Alloy, Promtail, Fluent Bit). Logs don't yet carry trace IDs; see
[Extending monitoring](extending-monitoring.md#correlating-logs-with-traces) to add them.

## Configuration

```yaml
observability:
  enabled: true                 # false = no providers, no /metrics, no HTTP instrumentation
  service_name: null            # defaults to `name`
  traces_sample_ratio: 1.0
  include_principal: true       # mcp_client_principal label on MCP metrics
  resource_attributes: {}       # extra target_info / span resource labels, e.g. {site: garage}
  prometheus:
    enabled: true
    port: null                  # null = /metrics on the main port; k8s profile: 9464
    host: 0.0.0.0
  otlp:
    endpoint: null              # e.g. http://otel-collector:4318 (OTLP/HTTP base URL)
    headers: {}                 # e.g. {x-scope-orgid: homelab} for Mimir/Tempo/Loki tenants
    traces: true
    metrics: false              # push metrics too (usually Prometheus covers them)
    export_interval_seconds: 30
```

Every key can be set from the environment, e.g. `MCPTEMPLATE_OBSERVABILITY__TRACES_SAMPLE_RATIO=0.2`.
The standard OpenTelemetry variables (`OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS`,
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, ...) also work when `otlp.endpoint` isn't set.

## Collecting with Prometheus

**Kubernetes with the Prometheus Operator** (kube-prometheus-stack):

```bash
kubectl apply -f deploy/k8s/monitoring.yaml    # ServiceMonitor (port "metrics") + PrometheusRule
```

Both carry `release: prometheus`. Change it to match your Prometheus's
`serviceMonitorSelector` / `ruleSelector`, which for kube-prometheus-stack is the Helm release
name. Check with
`kubectl get prometheus -A -o jsonpath='{..serviceMonitorSelector}'`.

**Kubernetes without the operator:** the pod template has `prometheus.io/scrape`, `port: 9464`
and `path: /metrics` annotations for annotation-based scrape configs. Load
`deploy/observability/alerts.yml` as a rule file, and change `job="mcptemplate"` in
`MCPTemplateDown` to your scrape job's name.

**A LAN box (local profile):**

```yaml
scrape_configs:
  - job_name: mcptemplate
    static_configs:
      - targets: ["192.168.1.20:8765"]   # /metrics on the main port in the local profile
```

## Pushing over OTLP

mcptemplate speaks **OTLP over HTTP** (port 4318 by convention), not gRPC.

| Destination | `otlp.endpoint` |
|---|---|
| OpenTelemetry Collector | `http://otel-collector.observability.svc:4318` |
| Jaeger v2 (all-in-one) | `http://jaeger:4318` |
| Grafana Tempo (OTLP receiver enabled) | `http://tempo.observability.svc:4318` |
| Grafana Cloud / hosted backends | their OTLP URL, with `headers: {Authorization: "Basic ..."}` from a Secret via env (`OTEL_EXPORTER_OTLP_HEADERS`) |

A Collector in the middle is the most flexible setup: mcptemplate sends everything to it, and it
handles batching, retries, tail sampling and routing. Example in
[Extending monitoring](extending-monitoring.md#routing-through-an-opentelemetry-collector).

Telemetry is flushed on shutdown. If the endpoint is unreachable, exporters log warnings and
drop data. MCP traffic is never blocked by telemetry.

## Grafana dashboard

`deploy/observability/grafana/mcptemplate-dashboard.json` (uid `mcptemplate-overview`). Filters:
data source, job, instance, tool, agent. Restarts are drawn as annotations.

| Row | Panels |
|---|---|
| Overview | instances up, version, uptime, tool calls/s, tool error rate, tool p95, auth failures/s, KV keys |
| Tools | calls/s by tool, error rate by tool, p50/p95/p99, p95 by tool, latency heatmap, per-tool summary table |
| Agents | tool calls/s by agent, failed tool calls by agent → tool |
| Protocol, HTTP & auth | MCP requests by method, HTTP requests by status, auth failures by reason, HTTP p95, open requests |
| Process & storage | memory, CPU, file descriptors, KV keys by namespace |

Thresholds match the alerts (error rate red at 20%, p95 red at 5s).

**Install:**

* kube-prometheus-stack: `kubectl apply -f deploy/k8s/grafana-dashboard.yaml`. The Grafana sidecar
  loads ConfigMaps labelled `grafana_dashboard: "1"`. If it only watches its own namespace, set
  `grafana.sidecar.dashboards.searchNamespace: ALL` or apply the ConfigMap there.
* Any Grafana: *Dashboards → New → Import*, upload the JSON, pick your Prometheus data source.

To change the dashboard, see [Extending monitoring](extending-monitoring.md#changing-the-dashboard).

## Alerts and runbooks

Rules: `deploy/observability/alerts.yml`, unit-tested by `alerts_test.yml`, and also packaged
as a `PrometheusRule` in `deploy/k8s/monitoring.yaml`.

### MCPTemplateDown (critical)

`up{job="mcptemplate"} == 0` for 5 minutes: Prometheus can't scrape an instance.

1. `kubectl -n mcp get pods -l app=mcptemplate`: is the pod running and ready?
2. If it's crash-looping, `kubectl -n mcp logs deploy/mcptemplate --previous` and look for config
   errors (YAML, unknown toolkit, unreadable tokens file).
3. If it's running, check the scrape path: `kubectl -n mcp port-forward deploy/mcptemplate 9464`
   then `curl localhost:9464/metrics`. Also check that the ServiceMonitor's port name (`metrics`)
   exists on the Service.
4. If the node is gone: the PVC is `ReadWriteOnce`, so the pod can only reschedule where the volume
   can attach.

### MCPTemplateToolErrorRate (warning)

A tool has failed more than 20% of its calls for 10 minutes. The alert's `gen_ai_tool_name`
label names it.

1. Dashboard → *Agents* → *Failed tool calls by agent and tool*. Is it one agent or all of them?
   * **One agent:** usually **permission denials**. The agent's token lacks the scope the tool
     needs, or the agent keeps sending bad arguments. Fix the token's scopes or the agent's prompt.
   * **All agents:** the tool or something it depends on is broken.
2. Find a failing call in your tracing backend: span `tools/call <tool>` with `error.type`.
3. Logs: `kubectl -n mcp logs deploy/mcptemplate | grep '<tool>'`. Unexpected exceptions are logged
   with tracebacks. `ToolError`s are logged at INFO without one.

### MCPTemplateSlowTool (warning)

A tool's p95 latency has been above 5s for 10 minutes.

1. Dashboard → *p95 latency by tool* and the heatmap: a sudden step (something it depends on got slow)
   or a gradual climb (load, or data growing)?
2. Trace a slow call: the child spans (e.g. `uptime.probe`) show where the time goes.
3. Check *CPU* and *Memory* for saturation, and *Open HTTP requests* for a pile-up.
4. If the tool is inherently slow (long jobs), raise the threshold for that tool. See
   [Extending monitoring](extending-monitoring.md#adding-or-changing-alerts).

### MCPTemplateAuthFailures (warning)

More than 0.2 refused requests per second for 10 minutes. The `reason` label says why.

* `invalid_token`: an agent has an old token (after a rotation) or a typo. If no agent of
  yours is failing, someone is guessing tokens. Check `uvicorn.access` logs for the source
  address, and tighten `auth.allowed_networks` / NetworkPolicy.
* `missing_token`: a misconfigured client, or a scanner hitting `/mcp`.
* `ip_not_allowed`: a legitimate client outside `auth.allowed_networks` (add its subnet), or a probe.

## Useful queries

```promql
# Tool calls per second, by tool
sum by (gen_ai_tool_name) (rate(mcp_server_operation_duration_seconds_count{mcp_method_name="tools/call"}[5m]))

# Error ratio per tool (what the alert uses)
sum by (gen_ai_tool_name) (rate(mcp_server_operation_duration_seconds_count{mcp_method_name="tools/call", error_type!=""}[5m]))
  / sum by (gen_ai_tool_name) (rate(mcp_server_operation_duration_seconds_count{mcp_method_name="tools/call"}[5m]))

# p95 latency per tool
histogram_quantile(0.95, sum by (le, gen_ai_tool_name) (rate(mcp_server_operation_duration_seconds_bucket{mcp_method_name="tools/call"}[5m])))

# Which agent uses which tool most (last 24h)
topk(10, sum by (mcp_client_principal, gen_ai_tool_name) (increase(mcp_server_operation_duration_seconds_count{mcp_method_name="tools/call"}[24h])))

# Permission denials and other tool errors per agent
sum by (mcp_client_principal) (rate(mcp_server_operation_duration_seconds_count{error_type="tool_error"}[5m]))

# Requests refused by Host-header protection (misconfigured allowed_hosts)
sum(rate(http_server_request_duration_seconds_count{http_response_status_code="421"}[5m]))
```

## Local sandbox

```bash
docker compose -f deploy/observability/docker-compose.yml up --build
```

| Service | URL | Notes |
|---|---|---|
| mcptemplate | http://localhost:8765/mcp | token `dev-token-change-me` (admin) |
| Prometheus | http://localhost:9090 | scrapes mcptemplate:9464 every 15s, loads alerts.yml |
| Jaeger | http://localhost:16686 | traces; service `mcptemplate-dev` |
| Grafana | http://localhost:3000 | dashboard provisioned as home; anonymous Viewer, `admin`/`admin` to edit |

The compose file uses `latest` image tags for convenience. Pin versions before depending on it.
