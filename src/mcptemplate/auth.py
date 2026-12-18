"""Authentication and authorization.

Design: the HTTP layer authenticates the request and produces the MCP SDK's own
`AuthenticatedUser` / `AccessToken` objects. Tools read identity through the SDK's
`get_access_token()`, so you can later swap static tokens for OAuth/JWT (e.g. an
in-cluster IdP) by changing only this module, never your toolkits.

Static tokens are fine for a home LAN. For anything multi-tenant, use OAuth.
"""

from __future__ import annotations

import functools
import hmac
import inspect
import ipaddress
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mcp.server.auth.middleware.auth_context import AuthContextMiddleware, get_access_token
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ToolError
from starlette.types import ASGIApp, Receive, Scope, Send

from mcptemplate.config import AuthConfig
from mcptemplate.telemetry import AUTH_FAILURES

log = logging.getLogger(__name__)

# Paths that must stay reachable without a token (k8s probes, metrics scrapers).
PUBLIC_PATHS = frozenset({"/healthz", "/readyz", "/metrics"})


@dataclass(frozen=True)
class Principal:
    name: str
    scopes: frozenset[str]

    def has(self, scope: str) -> bool:
        return "admin" in self.scopes or scope in self.scopes


ANONYMOUS = Principal(name="anonymous", scopes=frozenset({"admin"}))


def current_principal() -> Principal:
    """The caller of the current tool. With auth disabled (stdio / mode=none) this is
    a local, fully trusted principal."""
    tok = get_access_token()
    if tok is None:
        return ANONYMOUS
    return Principal(name=tok.client_id, scopes=frozenset(tok.scopes))


class PermissionDenied(ToolError):
    """Shown to the calling agent as a normal tool error, with the reason."""


def requires_scope(scope: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator for tool functions: refuse the call unless the caller holds `scope`.

    Place it *under* the @mcp.tool() decorator. functools.wraps keeps the signature so
    the SDK still generates the right input schema.
    """

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        def check() -> None:
            p = current_principal()
            if not p.has(scope):
                raise PermissionDenied(f"'{p.name}' lacks scope '{scope}' for {fn.__name__}")

        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def awrapper(*a: Any, **kw: Any) -> Any:
                check()
                return await fn(*a, **kw)

            awrapper.__mcptemplate_scope__ = scope  # type: ignore[attr-defined]
            return awrapper

        @functools.wraps(fn)
        def wrapper(*a: Any, **kw: Any) -> Any:
            check()
            return fn(*a, **kw)

        wrapper.__mcptemplate_scope__ = scope  # type: ignore[attr-defined]
        return wrapper

    return deco


class StaticTokenAuthMiddleware:
    """ASGI middleware: IP allowlist + static bearer tokens, constant-time compared."""

    def __init__(self, app: ASGIApp, config: AuthConfig):
        self.app = AuthContextMiddleware(app)  # puts the user into the SDK's contextvar
        self.config = config
        self.networks = [ipaddress.ip_network(n, strict=False) for n in config.allowed_networks]
        self.tokens = [
            (t.token.get_secret_value().encode(), t.name, list(t.scopes)) for t in config.tokens
        ]
        if config.mode == "static" and not self.tokens:
            log.warning("auth.mode=static but no tokens are configured: every request will be refused")

    def _ip_allowed(self, scope: Scope) -> bool:
        if not self.networks:
            return True
        client = scope.get("client")
        if not client:
            return False
        try:
            ip = ipaddress.ip_address(client[0])
        except ValueError:
            return False
        return any(ip in n for n in self.networks)

    def _lookup(self, presented: bytes) -> tuple[str, list[str]] | None:
        match = None
        for secret, name, scopes in self.tokens:  # check every token: no timing shortcut
            if hmac.compare_digest(secret, presented):
                match = (name, scopes)
        return match

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        if not self._ip_allowed(scope):
            AUTH_FAILURES.add(1, {"reason": "ip_not_allowed"})
            await _reject(send, 403, "client address not allowed")
            return

        if self.config.mode == "none":
            await self.app(scope, receive, send)
            return

        header = dict(scope.get("headers", [])).get(b"authorization", b"")
        if not header.lower().startswith(b"bearer "):
            AUTH_FAILURES.add(1, {"reason": "missing_token"})
            await _reject(send, 401, "missing bearer token")
            return
        found = self._lookup(header[7:].strip())
        if found is None:
            AUTH_FAILURES.add(1, {"reason": "invalid_token"})
            await _reject(send, 401, "invalid token")
            return

        name, scopes = found
        scope["user"] = AuthenticatedUser(AccessToken(token="<redacted>", client_id=name, scopes=scopes))
        await self.app(scope, receive, send)


async def _reject(send: Send, status: int, msg: str) -> None:
    body = json.dumps({"error": msg}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    if status == 401:
        headers.append((b"www-authenticate", b'Bearer realm="mcptemplate"'))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
