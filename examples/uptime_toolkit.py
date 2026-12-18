"""Tutorial toolkit: HTTP uptime checks for homelab services.

This is the worked example in docs/extending.md and docs/extending-monitoring.md, and it is
covered by tests/test_example_uptime.py. It shows every toolkit feature:

  * options from config            (targets, timeout)
  * a lifespan-managed resource    (one shared httpx.AsyncClient)
  * scopes                         (anyone with `read` can check; `write` to add a target)
  * ToolError                      (messages the agent can act on)
  * persistent state in data_dir   (targets added at runtime survive restarts)
  * custom metrics + spans         (uptime_check_duration_seconds, uptime_checks_total)
  * a readiness check              (/readyz goes 503 until the client exists)

Enable it:

    toolkits:
      - name: examples.uptime_toolkit:UptimeToolkit
        options:
          timeout: 3
          targets:
            nas: http://192.168.1.10:5000
            homeassistant: http://192.168.1.30:8123/api/
"""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mcptemplate import Toolkit, ToolkitContext, current_principal, requires_scope


class UptimeToolkit(Toolkit):
    name = "uptime"
    description = "HTTP uptime checks for named services"

    def __init__(self) -> None:
        self.client: httpx.AsyncClient | None = None
        self.targets: dict[str, str] = {}

    def register(self, mcp: MCPServer, ctx: ToolkitContext) -> None:
        timeout = float(ctx.options.get("timeout", 3.0))
        state_file = ctx.data_dir / "targets.json"

        # Targets from config, plus any added at runtime (persisted in the toolkit's data dir).
        self.targets = dict(ctx.options.get("targets", {}))
        if state_file.exists():
            self.targets.update(json.loads(state_file.read_text()))

        # --- custom telemetry (see docs/extending-monitoring.md)
        check_duration = ctx.meter.create_histogram(
            "uptime.check.duration", unit="s", description="Duration of uptime checks",
            explicit_bucket_boundaries_advisory=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10))
        checks = ctx.meter.create_counter(
            "uptime.checks", unit="{check}", description="Uptime checks performed, by result")

        async def probe(name: str) -> dict[str, Any]:
            url = self.targets[name]
            start = time.perf_counter()
            with ctx.tracer.start_as_current_span("uptime.probe", attributes={"uptime.target": name}) as span:
                try:
                    r = await self.client.get(url, timeout=timeout)
                    result = {"target": name, "url": url, "up": r.status_code < 500,
                              "status": r.status_code}
                except httpx.HTTPError as e:
                    result = {"target": name, "url": url, "up": False, "error": type(e).__name__}
                elapsed = time.perf_counter() - start
                result["seconds"] = round(elapsed, 4)
                span.set_attribute("uptime.up", result["up"])
            attrs = {"uptime.target": name, "uptime.result": "up" if result["up"] else "down"}
            check_duration.record(elapsed, attrs)
            checks.add(1, attrs)
            return result

        @mcp.tool()
        @requires_scope("read")
        def list_targets() -> dict[str, str]:
            """Services this server can check, as {name: url}."""
            return self.targets

        @mcp.tool()
        @requires_scope("read")
        async def check(target: str) -> dict[str, Any]:
            """Check whether a named service responds over HTTP. A 5xx response or no answer
            counts as down. Use list_targets to see the names."""
            if target not in self.targets:
                raise ToolError(f"Unknown target {target!r}. Known: {sorted(self.targets)}")
            return await probe(target)

        @mcp.tool()
        @requires_scope("read")
        async def check_all() -> list[dict[str, Any]]:
            """Check every known service and report which are down."""
            return [await probe(name) for name in sorted(self.targets)]

        @mcp.tool()
        @requires_scope("write")
        def add_target(name: str, url: str) -> str:
            """Add (or replace) a named service to check. Persists across restarts."""
            if not url.startswith(("http://", "https://")):
                raise ToolError("url must start with http:// or https://")
            self.targets[name] = url
            runtime = json.loads(state_file.read_text()) if state_file.exists() else {}
            runtime[name] = url
            state_file.write_text(json.dumps(runtime, indent=2))
            ctx.logger.info("%s added uptime target %s -> %s", current_principal().name, name, url)
            return f"added {name}"

    def lifespan(self, ctx: ToolkitContext):
        @asynccontextmanager
        async def run():
            async with httpx.AsyncClient(follow_redirects=True) as client:
                self.client = client
                yield client
            self.client = None

        return run()

    async def ready(self) -> bool:
        return self.client is not None
