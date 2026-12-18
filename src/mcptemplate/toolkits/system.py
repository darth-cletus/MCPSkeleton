"""System toolkit: identity, server info and basic host facts. Safe and read-only."""

from __future__ import annotations

import os
import platform
import socket
import time
from datetime import datetime, timezone
from typing import Any

from mcp.server.mcpserver import MCPServer

from mcptemplate import __version__
from mcptemplate.auth import current_principal
from mcptemplate.toolkit import Toolkit, ToolkitContext

_STARTED = time.time()


class SystemToolkit(Toolkit):
    name = "system"
    description = "Identity, server info and host facts (read-only)"

    def register(self, mcp: MCPServer, ctx: ToolkitContext) -> None:
        settings = ctx.settings
        expose_host = ctx.options.get("expose_host_info", True)

        @mcp.tool()
        def whoami() -> dict[str, Any]:
            """Return the calling agent's identity and granted scopes."""
            p = current_principal()
            return {"name": p.name, "scopes": sorted(p.scopes)}

        @mcp.tool()
        def server_info() -> dict[str, Any]:
            """Describe this MCP server: name, profile, version, uptime and enabled toolkits."""
            return {
                "name": settings.name,
                "profile": settings.profile,
                "version": __version__,
                "uptime_seconds": int(time.time() - _STARTED),
                "toolkits": [t.name for t in settings.toolkits if t.enabled],
                "server_time": datetime.now(timezone.utc).isoformat(),
            }

        if expose_host:

            @mcp.tool()
            def host_info() -> dict[str, Any]:
                """Basic facts about the machine (or pod) running the server."""
                info: dict[str, Any] = {
                    "hostname": socket.gethostname(),
                    "platform": platform.platform(),
                    "python": platform.python_version(),
                    "cpu_count": os.cpu_count(),
                }
                if hasattr(os, "getloadavg"):
                    info["load_avg"] = [round(x, 2) for x in os.getloadavg()]
                if pod := os.environ.get("POD_NAME"):  # injected by the k8s Downward API
                    info["k8s"] = {"pod": pod, "namespace": os.environ.get("POD_NAMESPACE"),
                                   "node": os.environ.get("NODE_NAME")}
                return info

        @mcp.resource("template://server/info", mime_type="application/json")
        def server_info_resource() -> dict[str, Any]:
            """Server description as a resource (for clients that prefer resources)."""
            return server_info()
