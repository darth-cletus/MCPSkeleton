"""Tests for the tutorial toolkit; also the template for testing your own toolkits
(see docs/extending.md, "Testing a toolkit")."""

from __future__ import annotations

import http.server
import threading

import pytest
from mcp import Client

from mcptemplate.app import build_server
from mcptemplate.config import ToolkitEntry


@pytest.fixture
def fake_service():
    """A tiny local HTTP service: /ok answers 200, /broken answers 503."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/ok" else 503)
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def uptime_settings(settings, fake_service):
    settings.toolkits = [ToolkitEntry(
        name="examples.uptime_toolkit:UptimeToolkit",
        options={"timeout": 2, "targets": {"good": f"{fake_service}/ok", "bad": f"{fake_service}/broken"}},
    )]
    return settings


async def test_check_up_and_down(uptime_settings):
    async with Client(build_server(uptime_settings).mcp) as c:
        good = (await c.call_tool("check", {"target": "good"})).structured_content
        bad = (await c.call_tool("check", {"target": "bad"})).structured_content
        assert good["up"] is True and good["status"] == 200
        assert bad["up"] is False and bad["status"] == 503

        unknown = await c.call_tool("check", {"target": "nope"})
        assert unknown.is_error and "Known: ['bad', 'good']" in unknown.content[0].text


async def test_unreachable_counts_as_down(uptime_settings):
    uptime_settings.toolkits[0].options["targets"] = {"dead": "http://127.0.0.1:1/"}
    async with Client(build_server(uptime_settings).mcp) as c:
        r = (await c.call_tool("check", {"target": "dead"})).structured_content
    # Linux refuses a closed port at once (ConnectError); Windows retries the SYN for ~2s,
    # which can outlast the 2s timeout (ConnectTimeout). Either way the target is down.
    assert r["up"] is False and r["error"] in ("ConnectError", "ConnectTimeout")


async def test_added_targets_persist(uptime_settings, fake_service):
    async with Client(build_server(uptime_settings).mcp) as c:
        await c.call_tool("add_target", {"name": "new", "url": f"{fake_service}/ok"})
        bad = await c.call_tool("add_target", {"name": "x", "url": "ftp://nope"})
        assert bad.is_error
    async with Client(build_server(uptime_settings).mcp) as c:  # "restart"
        targets = (await c.call_tool("list_targets", {})).structured_content
    assert "new" in targets


async def test_ready_tracks_lifespan(uptime_settings):
    server = build_server(uptime_settings)
    assert await server.ready() == {"uptime": False}  # client not created yet
    async with Client(server.mcp):
        assert await server.ready() == {"uptime": True}


async def test_uptime_metrics(uptime_settings):
    """The example from docs/extending-monitoring.md, "Testing your metrics"."""
    from prometheus_client.parser import text_string_to_metric_families

    from mcptemplate.telemetry import render_prometheus

    async with Client(build_server(uptime_settings).mcp) as c:
        await c.call_tool("check", {"target": "bad"})
    body, _ = render_prometheus()
    samples = [s for f in text_string_to_metric_families(body.decode()) for s in f.samples]
    assert any(s.name == "uptime_checks_total" and s.labels["uptime_result"] == "down" for s in samples)
    assert any(s.name == "uptime_check_duration_seconds_count" and s.labels["uptime_target"] == "bad"
               for s in samples)
