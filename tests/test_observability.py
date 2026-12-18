"""Observability: Prometheus exposition, MCP/HTTP/auth metrics, spans, trace propagation."""

from __future__ import annotations

import socket

import httpx
from prometheus_client.parser import text_string_to_metric_families

from mcptemplate.config import Settings
from mcptemplate.telemetry import start_prometheus_server
from tests.conftest import READER, WRITER
from tests.test_http import client_for


def samples(base: str, url: str | None = None) -> list:
    text = httpx.get(url or f"{base}/metrics").text
    return [s for fam in text_string_to_metric_families(text) for s in fam.samples]


def find(all_samples: list, name: str, **labels: str) -> list:
    return [s for s in all_samples if s.name == name
            and all(s.labels.get(k) == v for k, v in labels.items())]


async def test_mcp_operation_metrics(live_server):
    async with client_for(live_server, WRITER) as c:
        await c.call_tool("whoami", {})
        await c.call_tool("kv_put", {"key": "a", "value": 1})
    s = samples(live_server)
    hit = find(s, "mcp_server_operation_duration_seconds_count",
               mcp_method_name="tools/call", gen_ai_tool_name="whoami", mcp_client_principal="writer")
    assert hit and hit[0].value >= 1
    assert find(s, "mcp_server_operation_duration_seconds_bucket", gen_ai_tool_name="kv_put", le="0.1")
    # the handshake is recorded too (2.x clients use server/discover; older ones initialize)
    assert {x.labels["mcp_method_name"] for x in s if x.name == "mcp_server_operation_duration_seconds_count"} \
        & {"server/discover", "initialize"}


async def test_tool_errors_are_labelled(live_server):
    async with client_for(live_server, READER) as c:
        r = await c.call_tool("kv_put", {"key": "x", "value": 1})  # reader lacks write
        assert r.is_error
    assert find(samples(live_server), "mcp_server_operation_duration_seconds_count",
                gen_ai_tool_name="kv_put", error_type="tool_error", mcp_client_principal="reader")


def test_http_and_auth_metrics(live_server):
    httpx.post(f"{live_server}/mcp", json={}, headers={"Authorization": "Bearer wrong"})
    httpx.post(f"{live_server}/mcp", json={})
    s = samples(live_server)
    assert find(s, "mcptemplate_auth_failures_total", reason="invalid_token")
    assert find(s, "mcptemplate_auth_failures_total", reason="missing_token")
    assert find(s, "http_server_request_duration_seconds_count", http_response_status_code="401")
    # probes and /metrics are excluded from HTTP telemetry (no noise from kubelet/Prometheus)
    assert not [x for x in s if x.name.startswith("http_server") and "/metrics" in str(x.labels)]


async def test_toolkit_metric_and_resource_info(live_server):
    async with client_for(live_server, WRITER) as c:
        await c.call_tool("kv_put", {"key": "k1", "value": 1})
        await c.call_tool("kv_put", {"key": "p1", "value": 1, "scope": "private"})
    s = samples(live_server)
    assert find(s, "mcptemplate_kv_keys", namespace_kind="shared")[0].value >= 1
    assert find(s, "mcptemplate_kv_keys", namespace_kind="private")[0].value >= 1
    info = find(s, "target_info")
    assert info and info[0].labels["service_name"] == "mcptemplate"
    assert info[0].labels["service_version"] == "0.1.0"


async def test_spans_emitted(live_server, spans):
    async with client_for(live_server, WRITER) as c:
        await c.call_tool("whoami", {})
    names = {s.name for s in spans.get_finished_spans()}
    tool_span = [s for s in spans.get_finished_spans() if s.name == "tools/call whoami"]
    assert tool_span, names
    assert tool_span[0].attributes["gen_ai.tool.name"] == "whoami"
    assert tool_span[0].resource.attributes["service.name"] == "mcptemplate"
    assert any(n.startswith("POST") for n in names)  # HTTP server span


async def test_agent_trace_context_via_meta(live_server, spans):
    """An instrumented agent's active trace flows through MCP `_meta` into the server span."""
    from opentelemetry import trace
    tracer = trace.get_tracer("test-agent")
    async with client_for(live_server, WRITER) as c:
        with tracer.start_as_current_span("agent.plan") as agent_span:
            await c.call_tool("whoami", {})
    tool = [s for s in spans.get_finished_spans() if s.name == "tools/call whoami"][0]
    assert tool.context.trace_id == agent_span.get_span_context().trace_id


def test_http_traceparent_bridged_into_mcp_span(live_server, spans):
    """A client that sends trace context only as an HTTP header (no `_meta`) still gets one
    connected trace: caller -> HTTP server span -> MCP span."""
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    base = {"Authorization": f"Bearer {WRITER}", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
    with httpx.Client(base_url=live_server, headers=base, timeout=10) as http:
        r = http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "raw", "version": "0"}}})
        session = {"mcp-session-id": r.headers["mcp-session-id"]}
        http.post("/mcp", headers=session, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        spans.clear()
        r = http.post("/mcp", headers={**session, "traceparent": f"00-{trace_id}-00f067aa0ba902b7-01"},
                      json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": "whoami", "arguments": {}}})
        assert r.status_code == 200 and "writer" in r.text

    finished = spans.get_finished_spans()
    tool = [s for s in finished if s.name == "tools/call whoami"][0]
    http_server = [s for s in finished if s.kind.name == "SERVER" and s.name.startswith("POST")]
    assert format(tool.context.trace_id, "032x") == trace_id
    assert tool.parent.span_id in {s.context.span_id for s in http_server}


def test_separate_metrics_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    s = Settings()
    s.observability.prometheus.port = port
    s.observability.prometheus.host = "127.0.0.1"
    start_prometheus_server(s)
    assert find(samples("", f"http://127.0.0.1:{port}/metrics"), "target_info")
