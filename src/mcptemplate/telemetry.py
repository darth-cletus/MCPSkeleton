"""Observability: OpenTelemetry traces + metrics, exposed to Prometheus and/or pushed over OTLP.

What you get with no extra code in your toolkits:

Traces
  * HTTP server span per request (incoming W3C `traceparent` is honoured).
  * MCP span per message, emitted by the MCP SDK itself (`tools/call kv_put`, with
    `gen_ai.tool.name`, `error.type`, ...). The SDK always creates these; they are
    no-ops until `setup()` installs a TracerProvider.
  * Propagation: trace context in the MCP message `_meta` (what instrumented SDK clients
    send) wins; otherwise the MCP span nests under the HTTP span, which continues any
    `traceparent` header. Either way an agent's call shows up as one connected trace.

Metrics (Prometheus names)
  * mcp_server_operation_duration_seconds   histogram  by mcp_method_name, gen_ai_tool_name,
                                                        error_type, mcp_client_principal
  * http_server_request_duration_seconds    histogram  by http_route-ish attrs, status code
  * mcptemplate_auth_failures_total            counter    by reason
  * target_info                             service.name, version, instance, profile
  * anything toolkits create via ctx.meter (e.g. mcptemplate_kv_keys)

OpenTelemetry providers are process-global and can be set once, so `setup()` is idempotent
and is called once per process (by the CLI, or by build_server for embedded use).
"""

from __future__ import annotations

import atexit
import logging
import os
import socket
import time
from typing import Any

# Emit the stable HTTP semantic conventions (http.server.request.duration in seconds)
# rather than the legacy ones. Must be set before the instrumentation is imported.
os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")

from mcp.server.auth.middleware.auth_context import get_access_token  # noqa: E402
from mcp.server.context import CallNext, HandlerResult, ServerMiddleware, ServerRequestContext  # noqa: E402
from mcp.shared.exceptions import MCPError  # noqa: E402
from mcp_types import CallToolResult  # noqa: E402
from opentelemetry import metrics, trace  # noqa: E402
from starlette.types import ASGIApp  # noqa: E402

from mcptemplate import __version__  # noqa: E402
from mcptemplate.config import Settings  # noqa: E402

log = logging.getLogger(__name__)

# Seconds-scale buckets: MCP calls range from sub-millisecond lookups to minute-long jobs.
DURATION_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)

# Instruments are created against the global (proxy) meter, so they can be defined at import
# time and start recording once setup() installs the real MeterProvider.
_meter = metrics.get_meter("mcptemplate", __version__)
MCP_DURATION = _meter.create_histogram(
    "mcp.server.operation.duration", unit="s",
    description="Duration of MCP requests handled by the server",
    explicit_bucket_boundaries_advisory=DURATION_BUCKETS,
)
AUTH_FAILURES = _meter.create_counter(
    "mcptemplate.auth.failures", unit="{failure}",
    description="Requests rejected by authentication or the IP allowlist",
)

_state: dict[str, Any] = {"configured": False, "include_principal": True}


def setup(settings: Settings, span_exporter: Any | None = None) -> bool:
    """Install tracer and meter providers. Returns False if already configured or disabled.

    `span_exporter` overrides OTLP for traces (tests pass an in-memory exporter)."""
    obs = settings.observability
    if _state["configured"] or not obs.enabled:
        return False
    _state["configured"] = True
    _state["include_principal"] = obs.include_principal

    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    resource = Resource.create({
        "service.name": obs.service_name or settings.name,
        "service.version": __version__,
        "service.instance.id": os.environ.get("POD_NAME") or socket.gethostname(),
        "deployment.environment.name": settings.profile,
        **({"k8s.namespace.name": os.environ["POD_NAMESPACE"]} if "POD_NAMESPACE" in os.environ else {}),
        **obs.resource_attributes,
    })

    otlp_on = bool(obs.otlp.endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
                   or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))

    def otlp_kwargs(signal: str) -> dict[str, Any]:
        kw: dict[str, Any] = {}
        if obs.otlp.endpoint:  # explicit config wins; otherwise exporters read OTEL_* env
            kw["endpoint"] = f"{obs.otlp.endpoint.rstrip('/')}/v1/{signal}"
        if obs.otlp.headers:
            kw["headers"] = obs.otlp.headers
        return kw

    # ---- metrics
    readers = []
    if obs.prometheus.enabled:
        from opentelemetry.exporter.prometheus import PrometheusMetricReader
        readers.append(PrometheusMetricReader())  # registers into prometheus_client's REGISTRY
    if otlp_on and obs.otlp.metrics:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        readers.append(PeriodicExportingMetricReader(
            OTLPMetricExporter(**otlp_kwargs("metrics")),
            export_interval_millis=int(obs.otlp.export_interval_seconds * 1000)))
    meter_provider = MeterProvider(resource=resource, metric_readers=readers)
    metrics.set_meter_provider(meter_provider)

    # ---- traces
    tracer_provider = TracerProvider(resource=resource,
                                     sampler=ParentBased(TraceIdRatioBased(obs.traces_sample_ratio)))
    if span_exporter is not None:
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    elif otlp_on and obs.otlp.traces:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(**otlp_kwargs("traces"))))
    trace.set_tracer_provider(tracer_provider)

    def _shutdown() -> None:  # flush buffered spans/metrics on exit
        tracer_provider.shutdown()
        meter_provider.shutdown()

    atexit.register(_shutdown)
    log.info("telemetry: prometheus=%s otlp=%s traces_sample_ratio=%s",
             "port %s" % obs.prometheus.port if obs.prometheus.port else
             ("/metrics" if obs.prometheus.enabled else "off"),
             obs.otlp.endpoint or ("env" if otlp_on else "off"), obs.traces_sample_ratio)
    return True


def start_prometheus_server(settings: Settings) -> None:
    """Serve /metrics on its own port (k8s profile default) instead of the main one."""
    p = settings.observability.prometheus
    if settings.observability.enabled and p.enabled and p.port:
        from prometheus_client import start_http_server
        start_http_server(p.port, addr=p.host)
        log.info("Prometheus metrics on http://%s:%d/metrics", p.host, p.port)


def render_prometheus() -> tuple[bytes, str]:
    from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def instrument_asgi(app: ASGIApp) -> ASGIApp:
    """HTTP server spans + http.server.request.duration, honouring incoming traceparent."""
    from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware
    return OpenTelemetryMiddleware(app, excluded_urls="/healthz,/readyz,/metrics")


class McpMetricsMiddleware(ServerMiddleware[Any]):
    """Records mcp.server.operation.duration for every MCP request.

    Runs inside the SDK's own tracing middleware, so it sits within the MCP span."""

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        if ctx.request_id is None:  # notifications aren't operations
            return await call_next(ctx)

        attrs: dict[str, str] = {"mcp.method.name": ctx.method}
        name = ctx.params.get("name") if ctx.params else None
        if ctx.method == "tools/call" and isinstance(name, str):
            attrs["gen_ai.tool.name"] = name
        elif ctx.method == "prompts/get" and isinstance(name, str):
            attrs["gen_ai.prompt.name"] = name
        if _state["include_principal"]:
            tok = get_access_token()
            attrs["mcp.client.principal"] = tok.client_id if tok else "local"

        start = time.perf_counter()
        try:
            result = await call_next(ctx)
        except MCPError as e:  # protocol-level error: record the JSON-RPC code
            attrs["error.type"] = str(e.error.code)
            raise
        except Exception as e:
            attrs["error.type"] = type(e).__qualname__
            raise
        else:
            match result:
                case CallToolResult(is_error=True) | {"isError": True}:
                    attrs["error.type"] = "tool_error"
                case _:
                    pass
            return result
        finally:
            MCP_DURATION.record(time.perf_counter() - start, attrs)
