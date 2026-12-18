"""Toolkits: the unit of reuse.

A toolkit is a class that registers tools, resources and prompts on the server.
The same toolkit runs unchanged under stdio, on your LAN, or in Kubernetes;
deployment differences live in Settings, not in tool code.

    class WeatherToolkit(Toolkit):
        name = "weather"

        def register(self, mcp, ctx):
            @mcp.tool()
            def forecast(city: str) -> str:
                ...

Toolkits are discovered two ways:
  * entry points in the "mcptemplate.toolkits" group (installable plugins), or
  * an import path in config: "my_package.tools:WeatherToolkit".
"""

from __future__ import annotations

import importlib
import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer
    from opentelemetry.metrics import Meter
    from opentelemetry.trace import Tracer

    from mcptemplate.config import Settings

log = logging.getLogger(__name__)
ENTRY_POINT_GROUP = "mcptemplate.toolkits"


@dataclass
class ToolkitContext:
    """What a toolkit gets to work with at registration time."""

    settings: Settings
    options: dict[str, Any]
    data_dir: Path  # a private, writable directory for this toolkit
    logger: logging.Logger
    extras: dict[str, Any] = field(default_factory=dict)  # shared between toolkits
    # OpenTelemetry handles scoped to this toolkit. Create counters/histograms/gauges with
    # ctx.meter and spans with ctx.tracer; they flow to Prometheus/OTLP automatically.
    meter: Meter | None = None
    tracer: Tracer | None = None


class Toolkit:
    name: ClassVar[str] = "unnamed"
    description: ClassVar[str] = ""

    def register(self, mcp: MCPServer, ctx: ToolkitContext) -> None:  # pragma: no cover
        raise NotImplementedError

    # Optional hooks for resources that need setup/teardown (DB pools, clients...).
    def lifespan(self, ctx: ToolkitContext) -> AbstractAsyncContextManager[Any] | None:
        return None

    async def ready(self) -> bool:
        """Readiness check, surfaced on /readyz. Override if you depend on something."""
        return True


def resolve_toolkit(name: str) -> type[Toolkit]:
    if ":" in name:
        module_name, _, attr = name.partition(":")
        cls = getattr(importlib.import_module(module_name), attr)
    else:
        matches = entry_points(group=ENTRY_POINT_GROUP, name=name)
        if not matches:
            available = sorted(ep.name for ep in entry_points(group=ENTRY_POINT_GROUP))
            raise LookupError(f"No toolkit named {name!r}. Installed: {available}")
        cls = next(iter(matches)).load()
    if not (isinstance(cls, type) and issubclass(cls, Toolkit)):
        raise TypeError(f"{name!r} does not resolve to a Toolkit subclass")
    return cls


def available_toolkits() -> list[str]:
    return sorted(ep.name for ep in entry_points(group=ENTRY_POINT_GROUP))
