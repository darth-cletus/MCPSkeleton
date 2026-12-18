# mcptemplate documentation

mcptemplate is a reusable Python framework for MCP servers that serve AI agents on a local
network or from Kubernetes. You write tools once, as **toolkits**. Configuration decides
where and how they run.

| Guide | Read it when you want to... |
|---|---|
| [Building](building.md) | set up a dev environment, run the tests, build the image, understand CI/CD and releases |
| [Extending](extending.md) | add your own tools: write, test, package and ship a toolkit, or specialize a deployment |
| [Monitoring](monitoring.md) | know what telemetry exists, wire up Prometheus/Grafana/OTLP, and act on alerts |
| [Extending monitoring](extending-monitoring.md) | add metrics and spans, write alerts, edit the dashboard, route telemetry elsewhere |
| [Operations](operations.md) | deploy, configure, manage tokens, back up, upgrade, scale and troubleshoot |

## Architecture in one picture

```
                    ┌──────────────────────── mcptemplate process ────────────────────────┐
  agents ──HTTP──▶  │ OTel HTTP instrumentation                                           │
                    │  └▶ IP allowlist + bearer-token auth (mcptemplate.auth)             │
                    │      └▶ Host-header check + MCP Streamable HTTP (MCP SDK, /mcp)     │
  agent ──stdio──▶  │          └▶ MCP middleware: SDK tracing → mcptemplate metrics       │
                    │              └▶ tools from toolkits: system │ kv │ your toolkits    │
                    │                                                                     │
                    │ /healthz /readyz (public)    OpenTelemetry ─▶ /metrics (Prometheus) │
                    │                                             └▶ OTLP push           │
                    └─────────────────────────────────────────────────────────────────────┘
```

## Key ideas

* **Toolkit**: a class that adds tools, resources and prompts. It's the unit of reuse.
  See [Extending](extending.md).
* **Profile**: `local` or `k8s`. A small set of defaults (logging format, session mode,
  metrics port, discovery). Profiles never change tool behavior.
* **Configuration precedence**: environment variables > YAML file > profile defaults.
  See the [configuration reference](operations.md#configuration-reference).
* **Identity**: each agent has its own bearer token with scopes (`read`, `write`, `admin`, or
  your own). Tools see the caller through `current_principal()`.
* **Telemetry**: OpenTelemetry throughout. Prometheus scrapes it; OTLP pushes it.

## Repository layout

```
src/mcptemplate/
  app.py          app factory: Settings → MCPServer (+ ASGI app with auth, probes, telemetry)
  auth.py         static-token auth, IP allowlist, Principal, requires_scope
  config.py       Settings model, profiles, config loading
  toolkit.py      Toolkit base class, ToolkitContext, discovery
  telemetry.py    OpenTelemetry setup, MCP metrics middleware, Prometheus exposure
  discovery.py    mDNS advertisement / browsing (LAN)
  logs.py         text / JSON logging to stderr
  cli.py          `mcptemplate` command
  toolkits/       built-in toolkits: system, kv
examples/         homelab_toolkit.py, uptime_toolkit.py (the tutorial in these docs)
config/           local.yaml, k8s.yaml
deploy/k8s/       Deployment/Service/Ingress, monitoring.yaml, grafana-dashboard.yaml (generated)
deploy/observability/  alerts + tests, Grafana dashboard + provisioning, docker-compose sandbox
scripts/          smoke_test.sh, gen_monitoring.py, check_dashboard.py
tests/            pytest suite
.github/          CI workflow, Dependabot
```
