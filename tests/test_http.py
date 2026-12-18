"""End-to-end over real HTTP: auth, scopes, identity, probes, host checks."""

from __future__ import annotations

import httpx
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from tests.conftest import ADMIN, READER, WRITER


def client_for(base: str, token: str | None) -> Client:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    http = httpx.AsyncClient(headers=headers, timeout=10)
    return Client(streamable_http_client(f"{base}/mcp", http_client=http))


def test_probes_are_public(live_server):
    assert httpx.get(f"{live_server}/healthz").text == "ok"
    r = httpx.get(f"{live_server}/readyz")
    assert r.status_code == 200 and r.json()["checks"] == {"system": True, "kv": True}
    assert httpx.get(f"{live_server}/metrics").status_code == 200


def test_mcp_requires_token(live_server):
    assert httpx.post(f"{live_server}/mcp", json={}).status_code == 401
    r = httpx.post(f"{live_server}/mcp", json={}, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401


def test_bad_host_header_rejected(live_server):
    r = httpx.post(f"{live_server}/mcp", json={},
                   headers={"Authorization": f"Bearer {READER}", "Host": "evil.example:80"})
    assert r.status_code == 421


async def test_identity_flows_into_tools(live_server):
    async with client_for(live_server, WRITER) as c:
        me = (await c.call_tool("whoami", {})).structured_content
    assert me == {"name": "writer", "scopes": ["read", "write"]}


async def test_scopes_enforced(live_server):
    async with client_for(live_server, READER) as c:
        denied = await c.call_tool("kv_put", {"key": "x", "value": 1})
        assert denied.is_error and "lacks scope 'write'" in denied.content[0].text
        ok = await c.call_tool("kv_get", {"key": "x"})
        assert not ok.is_error
    async with client_for(live_server, ADMIN) as c:  # admin implies every scope
        assert not (await c.call_tool("kv_put", {"key": "x", "value": 1})).is_error


async def test_private_namespace_isolated(live_server):
    async with client_for(live_server, WRITER) as c:
        await c.call_tool("kv_put", {"key": "secret", "value": "w", "scope": "private"})
        await c.call_tool("kv_put", {"key": "note", "value": "hi"})
    async with client_for(live_server, ADMIN) as c:
        assert (await c.call_tool("kv_get", {"key": "secret", "scope": "private"})).structured_content["result"] is None
        note = (await c.call_tool("kv_get", {"key": "note"})).structured_content["result"]
        assert note["value"] == "hi" and note["owner"] == "writer"


@pytest.fixture
def lan_only(settings):
    settings.auth.allowed_networks = ["192.168.0.0/16"]
    return settings


def test_ip_allowlist(lan_only, live_server):
    r = httpx.post(f"{live_server}/mcp", json={}, headers={"Authorization": f"Bearer {READER}"})
    assert r.status_code == 403  # we connect from 127.0.0.1, outside the allowlist
