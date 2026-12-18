"""In-process tests: tools behave correctly, independent of transport."""

from __future__ import annotations

import time

from mcp import Client

from mcptemplate.app import build_server
from mcptemplate.config import ToolkitEntry


async def test_tools_listed(settings):
    server = build_server(settings)
    async with Client(server.mcp) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert {"whoami", "server_info", "host_info", "kv_get", "kv_put", "kv_compare_and_set"} <= names


async def test_kv_roundtrip_and_cas(settings):
    server = build_server(settings)
    async with Client(server.mcp) as c:
        await c.call_tool("kv_put", {"key": "task/1", "value": {"status": "done", "n": 3}})
        got = (await c.call_tool("kv_get", {"key": "task/1"})).structured_content["result"]
        assert got["value"] == {"status": "done", "n": 3}

        assert (await c.call_tool("kv_list", {"prefix": "task/"})).structured_content["result"] == ["task/1"]

        # lock semantics
        cas = lambda exp, val: c.call_tool("kv_compare_and_set", {"key": "lock", "expected": exp, "value": val})
        assert (await cas(None, "a")).structured_content["result"] is True
        assert (await cas(None, "b")).structured_content["result"] is False
        assert (await cas("a", None)).structured_content["result"] is True  # release by swapping


async def test_kv_ttl_expires(settings):
    server = build_server(settings)
    async with Client(server.mcp) as c:
        await c.call_tool("kv_put", {"key": "tmp", "value": 1, "ttl_seconds": 0.2})
        time.sleep(0.3)
        assert (await c.call_tool("kv_get", {"key": "tmp"})).structured_content["result"] is None


async def test_kv_persists_across_restart(settings):
    async with Client(build_server(settings).mcp) as c:
        await c.call_tool("kv_put", {"key": "k", "value": "v"})
    async with Client(build_server(settings).mcp) as c:
        got = (await c.call_tool("kv_get", {"key": "k"})).structured_content["result"]
    assert got["value"] == "v"


async def test_custom_toolkit_by_import_path(settings):
    settings.toolkits.append(ToolkitEntry(name="examples.homelab_toolkit:HomelabToolkit",
                                          options={"hosts": {"me": "127.0.0.1"}}))
    server = build_server(settings)
    async with Client(server.mcp) as c:
        r = await c.call_tool("check_port", {"host": "me", "port": 1})
        assert r.structured_content["open"] is False
        bad = await c.call_tool("check_port", {"host": "8.8.8.8", "port": 53})
        assert bad.is_error


async def test_disabled_toolkit_not_loaded(settings):
    settings.toolkits = [ToolkitEntry(name="system"), ToolkitEntry(name="kv", enabled=False)]
    async with Client(build_server(settings).mcp) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert "kv_get" not in names and "whoami" in names
