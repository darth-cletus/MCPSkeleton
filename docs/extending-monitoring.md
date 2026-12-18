# Extending monitoring

How to add your own metrics and spans, write and test alerts, change the dashboard, and route
telemetry to other backends. Read [Monitoring](monitoring.md) first for what exists already.

* [Tutorial: instrumenting the uptime toolkit](#tutorial-instrumenting-the-uptime-toolkit)
* [Choosing instruments](#choosing-instruments)
* [Naming, units and labels](#naming-units-and-labels)
* [Testing your metrics](#testing-your-metrics)
* [Adding or changing alerts](#adding-or-changing-alerts)
* [Changing the dashboard](#changing-the-dashboard)
* [Recording rules](#recording-rules)
* [Correlating logs with traces](#correlating-logs-with-traces)
* [Routing through an OpenTelemetry Collector](#routing-through-an-opentelemetry-collector)
* [Metrics from middleware](#metrics-from-middleware)

## Tutorial: instrumenting the uptime toolkit

[`examples/uptime_toolkit.py`](../examples/uptime_toolkit.py) (built in [Extending](extending.md#tutorial-an-uptime-check-toolkit))
records how long each check takes, counts results, and traces each probe.

### Create instruments once, in `register`

```python
check_duration = ctx.meter.create_histogram(
    "uptime.check.duration", unit="s", description="Duration of uptime checks",
    explicit_bucket_boundaries_advisory=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10))
checks = ctx.meter.create_counter(
    "uptime.checks", unit="{check}", description="Uptime checks performed, by result")
```

`ctx.meter` is scoped to the toolkit (`otel_scope_name="mcptemplate.toolkit.uptime"`). Create
instruments in `register`, never per call.

### Record in the tool path, and wrap the work in a span

```python
with ctx.tracer.start_as_current_span("uptime.probe", attributes={"uptime.target": name}) as span:
    ...                                   # the HTTP request
    span.set_attribute("uptime.up", result["up"])
attrs = {"uptime.target": name, "uptime.result": "up" if result["up"] else "down"}
check_duration.record(elapsed, attrs)
checks.add(1, attrs)
```

The span becomes a child of the SDK's `tools/call check` span, and so part of the calling
agent's trace.

### What Prometheus sees

```
uptime_check_duration_seconds_bucket{uptime_result="down",uptime_target="nas",le="0.5",...} 3
uptime_check_duration_seconds_count{uptime_result="down",uptime_target="nas",...} 3
uptime_check_duration_seconds_sum{...} 0.0123
uptime_checks_total{uptime_result="down",uptime_target="nas",...} 3
```

`uptime.check.duration` with unit `s` became `uptime_check_duration_seconds`. The counter gained
`_total`, and its curly-brace unit (`{check}`) is only an annotation, so it adds no suffix.

## Choosing instruments

| You want | Instrument | Example |
|---|---|---|
| count events | `create_counter` (only goes up) | requests, retries, bytes sent |
| durations or sizes, with percentiles | `create_histogram` | call latency, payload size |
| a value that goes up and down, which you change | `create_up_down_counter` | jobs in flight, open connections |
| a value you read on demand | `create_observable_gauge(callbacks=[fn])` | queue depth, keys in a store, disk free |

**Observable gauges and multiple server instances:** OpenTelemetry keeps the *first*
instrument registered under a name in a process. If your toolkit could be built more than once
in one process (tests, embedding), register the gauge once and have the callback read every
live instance. `kv.py` shows this with `_register_store_for_metrics` and a `WeakSet`. In
production, one server per process, this doesn't matter.

**Histogram buckets:** without `explicit_bucket_boundaries_advisory`, the SDK uses
millisecond-scale defaults (0 to 10000), which are wrong for a unit of `s`. Always pass
boundaries that cover the latencies you expect.

## Naming, units and labels

* **Names:** `<toolkit>.<thing>.<measure>`, dot-separated, lowercase (`uptime.check.duration`).
  Don't put the unit or `_total` in the name; the exporter adds them.
* **Units:** UCUM: `s`, `ms`, `By` (bytes), `1` (ratio), or `{thing}` for counts. Prefer seconds.
* **Attribute names:** namespaced and dotted (`uptime.target`). Reuse OpenTelemetry semantic
  convention names where they fit (`error.type`, `http.response.status_code`, `gen_ai.tool.name`).
* **Cardinality:** every distinct combination of label values is a separate Prometheus series.
  Use bounded values: target names from config, result enums, status codes. **Never** use raw
  URLs, user input, IDs, timestamps or error messages as labels. Put those on span attributes.
  The `mcp_client_principal` label is fine for a handful of agents. Turn it off
  (`observability.include_principal: false`) for hundreds.

## Testing your metrics

Read the Prometheus output in a test, the same way `tests/test_observability.py` does:

```python
from prometheus_client.parser import text_string_to_metric_families
from mcptemplate.telemetry import render_prometheus

async def test_uptime_metrics(uptime_settings):           # fixture from tests/test_example_uptime.py
    async with Client(build_server(uptime_settings).mcp) as c:
        await c.call_tool("check", {"target": "bad"})
    body, _ = render_prometheus()
    samples = [s for f in text_string_to_metric_families(body.decode()) for s in f.samples]
    assert any(s.name == "uptime_checks_total" and s.labels["uptime_result"] == "down" for s in samples)
```

Telemetry is set up once per test session in `conftest.py`, so values accumulate across tests.
Assert "exists" or "at least", not exact counts. To check spans, use the `spans` fixture
(an in-memory exporter) and look up spans by name.

By hand: run the server and `curl -s localhost:8765/metrics | grep uptime_` (local profile), or
port 9464 in the k8s profile.

## Adding or changing alerts

Alert rules have one source, `deploy/observability/alerts.yml`, with unit tests in
`deploy/observability/alerts_test.yml`.

1. **Write the rule.** For example, alert when a target has returned only "down" for 10 minutes:

   ```yaml
         - alert: UptimeTargetDown
           expr: |
             sum by (uptime_target) (increase(uptime_checks_total{uptime_result="down"}[10m])) > 0
               unless
             sum by (uptime_target) (increase(uptime_checks_total{uptime_result="up"}[10m])) > 0
           for: 5m
           labels: {severity: warning}
           annotations:
             summary: "{{ $labels.uptime_target }} has failed every uptime check for 10m+"
   ```

   This toolkit only checks when an agent asks, so with no checks there's no data and no alert.
   For continuous monitoring, add a background loop in the toolkit's `lifespan` that calls
   `probe` on a schedule.

2. **Test it.** Add a case to `alerts_test.yml` with synthetic series, the expected alerts, and
   when they should fire:

   ```yaml
     - interval: 1m
       input_series:
         - series: 'uptime_checks_total{uptime_target="nas", uptime_result="down"}'
           values: '0+1x30'      # one failed check per minute
         - series: 'uptime_checks_total{uptime_target="router", uptime_result="up"}'
           values: '0+1x30'
       alert_rule_test:
         - eval_time: 20m
           alertname: UptimeTargetDown
           exp_alerts:
             - exp_labels: {severity: warning, uptime_target: nas}
               exp_annotations: {summary: "nas has failed every uptime check for 10m+"}
   ```

3. **Run the checks and regenerate the Kubernetes manifest:**

   ```bash
   cd deploy/observability && promtool check rules alerts.yml && promtool test rules alerts_test.yml && cd -
   python scripts/gen_monitoring.py          # updates deploy/k8s/monitoring.yaml
   kubectl apply -f deploy/k8s/monitoring.yaml
   ```

   No local promtool? `docker run --rm -v "$PWD/deploy/observability:/w" -w /w --entrypoint promtool prom/prometheus:v3.17.0 test rules alerts_test.yml`.

**Tuning existing alerts:** to exempt a long-running tool from `MCPTemplateSlowTool`, add
`gen_ai_tool_name!="nightly_report"` to its selector, or add a separate rule with a higher
threshold for that tool. Update the test, then regenerate.

**Routing:** alerts carry a `severity` label (`critical` / `warning`). Route on it in
Alertmanager (or Grafana Alerting) to send critical alerts to your phone and warnings to chat.

## Changing the dashboard

The dashboard JSON is the source of truth. The ConfigMap is generated from it.

1. Edit in Grafana (the local sandbox works well: `admin`/`admin` on :3000).
2. Export: *Share → Export → Save to file*. Leave *Export for sharing externally* **off**, so
   the `${datasource}` variable stays as it is instead of becoming an import-time input.
3. Save it over `deploy/observability/grafana/mcptemplate-dashboard.json`. Keep `uid: mcptemplate-overview`
   so links and provisioning keep working.
4. Regenerate and validate:

   ```bash
   python scripts/gen_monitoring.py                                  # updates the ConfigMap
   python scripts/check_dashboard.py --out build/dashcheck --promtool promtool
   ```

   `check_dashboard.py` checks that panels don't overlap, every query uses `${datasource}`, and
   no `$variable` is undefined. It then starts a real mcptemplate, sends traffic, and confirms
   **every query returns data** against what the server actually exports. CI runs the same check.

**Adding a panel for a toolkit metric** (e.g. uptime results). Every query should use the
dashboard's selectors so the filters apply:

```json
{
  "type": "timeseries",
  "title": "Uptime checks by target and result",
  "datasource": {"type": "prometheus", "uid": "${datasource}"},
  "targets": [{
    "refId": "A",
    "datasource": {"type": "prometheus", "uid": "${datasource}"},
    "expr": "sum by (uptime_target, uptime_result) (rate(uptime_checks_total{job=~\"$job\", instance=~\"$instance\"}[$__rate_interval]))",
    "legendFormat": "{{uptime_target}} {{uptime_result}}"
  }],
  "fieldConfig": {"defaults": {"unit": "reqps"}, "overrides": []},
  "gridPos": {"h": 8, "w": 12, "x": 0, "y": 64}
}
```

`check_dashboard.py` only knows the metrics from the toolkits it loads (`system`, `kv`). If you
add panels for your own toolkits, add them to its `toolkits=[...]` and traffic sections too, or
the "returns data" check fails for those panels.

## Recording rules

When a dashboard or alert expression is expensive (many series, long ranges), precompute it:

```yaml
groups:
  - name: mcptemplate.recording
    interval: 30s
    rules:
      - record: mcptemplate:tool_calls:rate5m
        expr: sum by (job, gen_ai_tool_name) (rate(mcp_server_operation_duration_seconds_count{mcp_method_name="tools/call"}[5m]))
      - record: mcptemplate:tool_errors:rate5m
        expr: sum by (job, gen_ai_tool_name) (rate(mcp_server_operation_duration_seconds_count{mcp_method_name="tools/call", error_type!=""}[5m]))
```

Then build panels and alerts on `mcptemplate:tool_errors:rate5m / mcptemplate:tool_calls:rate5m`.
At homelab scale you rarely need this.

## Correlating logs with traces

JSON logs don't include trace IDs yet. To add them, so you can jump from a log line to its trace
(Grafana's Loki → Tempo "derived fields"), extend `JsonFormatter.format` in `src/mcptemplate/logs.py`:

```python
from opentelemetry import trace

        span_ctx = trace.get_current_span().get_span_context()
        if span_ctx.is_valid:
            out["trace_id"] = format(span_ctx.trace_id, "032x")
            out["span_id"] = format(span_ctx.span_id, "016x")
```

Log lines written inside a tool call then carry the trace of that call.

## Routing through an OpenTelemetry Collector

Point mcptemplate at a Collector and let it handle routing, batching, retries and sampling:

```yaml
# mcptemplate config
observability:
  otlp: {endpoint: http://otel-collector.observability.svc:4318}
```

A minimal Collector pipeline (the `otelcol-contrib` distribution, which includes
`tail_sampling`) that keeps every error trace and every slow trace, samples 10% of the rest,
and sends them to Tempo:

```yaml
receivers:
  otlp:
    protocols:
      http: {endpoint: 0.0.0.0:4318}
processors:
  batch: {}
  tail_sampling:
    decision_wait: 10s
    policies:
      - {name: errors, type: status_code, status_code: {status_codes: [ERROR]}}
      - {name: slow, type: latency, latency: {threshold_ms: 2000}}
      - {name: sample, type: probabilistic, probabilistic: {sampling_percentage: 10}}
exporters:
  otlphttp/tempo:
    endpoint: http://tempo.observability.svc:4318
service:
  pipelines:
    traces:
      receivers: [otlp]
      processors: [tail_sampling, batch]
      exporters: [otlphttp/tempo]
```

This is an illustrative example: check processor options against your Collector version. With
tail sampling in the Collector, keep `traces_sample_ratio: 1.0` in mcptemplate so the Collector
sees complete traces.

To push **metrics** through the Collector as well (for example to Mimir or Grafana Cloud), set
`otlp.metrics: true` and add a metrics pipeline. You can then turn off Prometheus scraping with
`prometheus.enabled: false`.

## Metrics from middleware

For metrics that apply to every tool (per-agent quotas, payload sizes), use an MCP middleware
instead of instrumenting each toolkit. `McpMetricsMiddleware` in `telemetry.py` is the model:
it creates its instrument at module level from `metrics.get_meter(...)`, reads `ctx.method` /
`ctx.params`, and records in a `finally:` block. Register your middleware as shown in
[Extending → Cross-cutting MCP middleware](extending.md#cross-cutting-mcp-middleware).
