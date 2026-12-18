"""Example: writing your own toolkit.

Enable it without packaging anything, by import path, in your config:

    toolkits:
      - name: system
      - name: kv
      - name: examples.homelab_toolkit:HomelabToolkit
        options:
          hosts: {nas: 192.168.1.10, printer: 192.168.1.40}

(Run from the repo root, or put the module on PYTHONPATH.) To ship it as a plugin,
add an entry point in your own package's pyproject.toml:

    [project.entry-points."mcptemplate.toolkits"]
    homelab = "my_pkg.homelab:HomelabToolkit"
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mcptemplate import Toolkit, ToolkitContext, current_principal, requires_scope


class HomelabToolkit(Toolkit):
    name = "homelab"
    description = "Reachability checks for named hosts on the LAN"

    def register(self, mcp: MCPServer, ctx: ToolkitContext) -> None:
        hosts: dict[str, str] = ctx.options.get("hosts", {})
        timeout = float(ctx.options.get("timeout", 1.5))
        log = ctx.logger

        async def tcp_open(addr: str, port: int) -> bool:
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(addr, port), timeout)
                w.close()
                return True
            except (OSError, asyncio.TimeoutError):
                return False

        @mcp.tool()
        def list_hosts() -> dict[str, str]:
            """Named hosts this server knows about."""
            return hosts

        @mcp.tool()
        @requires_scope("read")
        async def check_port(host: str, port: int) -> dict[str, Any]:
            """Check whether a TCP port is open on a named host. Only named hosts are allowed,
            so agents can't use this server to scan arbitrary addresses."""
            if host not in hosts:
                raise ToolError(f"Unknown host {host!r}; allowed: {sorted(hosts)}")
            ok = await tcp_open(hosts[host], port)
            log.info("%s probed %s:%d -> %s", current_principal().name, host, port, ok)
            return {"host": host, "address": hosts[host], "port": port, "open": ok}

        @mcp.prompt()
        def triage(host: str) -> str:
            """A prompt template agents can request."""
            return f"Host '{host}' seems unhealthy. Use check_port on 22, 80 and 443, then summarize."

    # Optional: set up / tear down shared resources (connection pools, clients...).
    def lifespan(self, ctx: ToolkitContext):
        @asynccontextmanager
        async def _lifespan():
            ctx.logger.info("homelab toolkit starting")
            yield {"started": True}
            ctx.logger.info("homelab toolkit stopping")

        return _lifespan()
