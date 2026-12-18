"""App factory: Settings in, server out. This is the only place transports are chosen."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from mcp.server.mcpserver import MCPServer
from opentelemetry import metrics, trace
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import ASGIApp

from mcptemplate import __version__
from mcptemplate.auth import StaticTokenAuthMiddleware
from mcptemplate.config import Settings
from mcptemplate import telemetry
from mcptemplate.toolkit import Toolkit, ToolkitContext, resolve_toolkit

log = logging.getLogger(__name__)
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


@dataclass
class TemplateServer:
    settings: Settings
    mcp: MCPServer
    toolkits: list[Toolkit] = field(default_factory=list)
    shared: dict[str, Any] = field(default_factory=dict)

    async def ready(self) -> dict[str, bool]:
        results = {}
        for tk in self.toolkits:
            try:
                results[tk.name] = bool(await tk.ready())
            except Exception:  # a failing check means "not ready", never a crash
                log.exception("readiness check failed for %s", tk.name)
                results[tk.name] = False
        return results


def build_server(settings: Settings) -> TemplateServer:
    telemetry.setup(settings)  # no-op if the process already configured telemetry
    shared: dict[str, Any] = {}
    loaded: list[tuple[Toolkit, ToolkitContext]] = []

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[dict[str, Any]]:
        async with AsyncExitStack() as stack:
            for tk, ctx in loaded:
                cm = tk.lifespan(ctx)
                if cm is not None:
                    shared[tk.name] = await stack.enter_async_context(cm)
            log.info("mcptemplate '%s' up: profile=%s toolkits=%s",
                     settings.name, settings.profile, [tk.name for tk, _ in loaded])
            yield shared

    mcp = MCPServer(
        name=settings.name,
        instructions=settings.instructions,
        version=__version__,
        log_level=settings.log_level.upper(),  # type: ignore[arg-type]
        lifespan=lifespan,
        middleware=[telemetry.McpMetricsMiddleware()],
    )

    for entry in settings.toolkits:
        if not entry.enabled:
            continue
        tk = resolve_toolkit(entry.name)()
        data_dir = settings.data_dir / tk.name
        data_dir.mkdir(parents=True, exist_ok=True)
        ctx = ToolkitContext(
            settings=settings, options=entry.options, data_dir=data_dir,
            logger=logging.getLogger(f"mcptemplate.toolkit.{tk.name}"), extras=shared,
            meter=metrics.get_meter(f"mcptemplate.toolkit.{tk.name}"),
            tracer=trace.get_tracer(f"mcptemplate.toolkit.{tk.name}"),
        )
        tk.register(mcp, ctx)
        loaded.append((tk, ctx))

    return TemplateServer(settings=settings, mcp=mcp, toolkits=[tk for tk, _ in loaded], shared=shared)


def _transport_security(settings: Settings) -> TransportSecuritySettings | None:
    http = settings.http
    if http.allowed_hosts:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=http.allowed_hosts,
            allowed_origins=http.allowed_origins,
        )
    if http.host in LOOPBACK:
        return None  # SDK applies its own loopback-only defaults
    log.warning(
        "Listening on %s with no http.allowed_hosts: Host-header (DNS rebinding) protection is off. "
        "Set http.allowed_hosts, e.g. ['mcp.lan:*', '192.168.1.20:*'].", http.host)
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


def build_http_app(server: TemplateServer) -> ASGIApp:
    settings = server.settings

    @server.mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz(_: Request) -> PlainTextResponse:  # liveness: process is serving
        return PlainTextResponse("ok")

    @server.mcp.custom_route("/readyz", methods=["GET"], include_in_schema=False)
    async def readyz(_: Request) -> JSONResponse:  # readiness: dependencies are OK
        checks = await server.ready()
        return JSONResponse({"ready": all(checks.values()), "checks": checks},
                            status_code=200 if all(checks.values()) else 503)

    prom = settings.observability.prometheus
    if settings.observability.enabled and prom.enabled and not prom.port:
        @server.mcp.custom_route("/metrics", methods=["GET"], include_in_schema=False)
        async def metrics_endpoint(_: Request) -> Response:
            body, content_type = telemetry.render_prometheus()
            return Response(body, media_type=content_type)

    app = server.mcp.streamable_http_app(
        streamable_http_path=settings.http.path,
        stateless_http=settings.http.stateless,
        json_response=settings.http.json_response,
        transport_security=_transport_security(settings),
        host=settings.http.host,
    )
    app = StaticTokenAuthMiddleware(app, settings.auth)
    # Outermost, so rejected requests (401/403) still show up in HTTP metrics and traces.
    return telemetry.instrument_asgi(app) if settings.observability.enabled else app
