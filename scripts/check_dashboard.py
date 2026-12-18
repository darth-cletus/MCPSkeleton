#!/usr/bin/env python3
"""Validate the Grafana dashboard against what mcptemplate really exports.

1. Structure: unique panel ids, panels inside the 24-column grid and not overlapping,
   every query on the ${datasource} variable, no undefined $variables.
2. Writes promtool inputs to --out:
     queries.rules.yml   every panel/variable/annotation query as a recording rule
                         -> `promtool check rules` validates PromQL syntax
     queries.test.yml    input series built from a LIVE mcptemplate's /metrics (real traffic:
                         two agents, a permission denial, auth failures) and one test per
                         query asserting it returns data
                         -> `promtool test rules` catches wrong metric/label names
3. With --promtool, runs both checks (e.g. --promtool promtool, or a docker command).

    python scripts/check_dashboard.py --out build/dashcheck --promtool promtool
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "deploy/observability/grafana/mcptemplate-dashboard.json"
BUILTIN_VARS = {"__rate_interval", "__range", "__interval", "__all"}
# Values used when evaluating queries; "All" selections become ".*" like the dashboard's allValue.
SUBST = {"$__rate_interval": "1m", "$__range": "1h", "$__interval": "1m",
         "$job": ".*", "$instance": ".*", "$tool": ".*", "$principal": ".*"}


# ------------------------------------------------------------------ structure
def check_structure(d: dict) -> list[str]:
    errors, ids, cells = [], set(), {}
    defined = {v["name"] for v in d["templating"]["list"]} | BUILTIN_VARS
    for p in d["panels"]:
        pid, g = p["id"], p["gridPos"]
        if pid in ids:
            errors.append(f"duplicate panel id {pid}")
        ids.add(pid)
        if g["x"] + g["w"] > 24:
            errors.append(f"panel {pid} '{p['title']}' exceeds the 24-column grid")
        for x in range(g["x"], g["x"] + g["w"]):
            for y in range(g["y"], g["y"] + g["h"]):
                if (x, y) in cells:
                    errors.append(f"panel {pid} '{p['title']}' overlaps panel {cells[(x, y)]}")
                    break
                cells[(x, y)] = pid
        if p["type"] == "row":
            continue
        if p.get("datasource", {}).get("uid") != "${datasource}":
            errors.append(f"panel {pid} '{p['title']}' does not use the ${{datasource}} variable")
        if not p.get("targets"):
            errors.append(f"panel {pid} '{p['title']}' has no queries")
        for t in p.get("targets", []):
            for var in re.findall(r"\$(\w+)", t["expr"]):
                if var not in defined:
                    errors.append(f"panel {pid} '{p['title']}' uses undefined variable ${var}")
    return sorted(set(errors))


# ------------------------------------------------------------------ queries
def collect_queries(d: dict) -> list[tuple[str, str]]:
    out = []
    for p in d["panels"]:
        for t in p.get("targets", []):
            out.append((f"panel {p['id']} '{p['title']}' {t['refId']}", t["expr"]))
    for a in d["annotations"]["list"]:
        if "expr" in a:
            out.append((f"annotation '{a['name']}'", a["expr"]))
    for v in d["templating"]["list"]:
        m = re.fullmatch(r"label_values\((.+),\s*(\w+)\)", v.get("definition", ""))
        if m:  # label_values(sel, label) has data iff `count by (label) (sel)` does
            out.append((f"variable ${v['name']}", f"count by ({m.group(2)}) ({m.group(1)})"))
    return out


def substitute(expr: str) -> str:
    for k in sorted(SUBST, key=len, reverse=True):  # longest first: $__range vs $__rate_interval
        expr = expr.replace(k, SUBST[k])
    return expr


# ------------------------------------------------------------------ live metrics sample
def live_metrics_sample() -> str:
    """Run mcptemplate in-process, drive realistic traffic, return its /metrics text."""
    sys.path.insert(0, str(ROOT / "src"))
    import httpx
    import uvicorn
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    from mcptemplate.app import build_http_app, build_server
    from mcptemplate.config import AuthConfig, Settings, TokenSpec, ToolkitEntry

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    settings = Settings(
        data_dir=Path(tempfile.mkdtemp()),
        http={"host": "127.0.0.1", "port": port},
        auth=AuthConfig(tokens=[TokenSpec(name="planner", token="p" * 24, scopes=["read", "write"]),
                                TokenSpec(name="viewer", token="v" * 24, scopes=["read"])]),
        toolkits=[ToolkitEntry(name="system"), ToolkitEntry(name="kv")],
    )
    server = uvicorn.Server(uvicorn.Config(build_http_app(build_server(settings)), host="127.0.0.1",
                                           port=port, log_level="warning", log_config=None))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"

    def client(tok: str) -> Client:
        return Client(streamable_http_client(f"{base}/mcp", http_client=httpx.AsyncClient(
            headers={"Authorization": f"Bearer {tok}"}, timeout=10)))

    async def traffic() -> None:
        async with client("p" * 24) as c:
            await c.call_tool("whoami", {})
            await c.call_tool("kv_put", {"key": "a", "value": 1})
            await c.call_tool("kv_put", {"key": "b", "value": 1, "scope": "private"})
            await c.call_tool("kv_get", {"key": "a"})
        async with client("v" * 24) as c:
            await c.call_tool("kv_put", {"key": "x", "value": 1})  # denied -> tool_error
            await c.call_tool("server_info", {})

    asyncio.run(traffic())
    httpx.post(f"{base}/mcp", json={})
    httpx.post(f"{base}/mcp", json={}, headers={"Authorization": "Bearer wrong"})
    text = httpx.get(f"{base}/metrics").text
    server.should_exit = True
    return text


def to_input_series(metrics_text: str) -> list[dict]:
    """Prometheus exposition -> promtool input_series, as if scraped every 15s for 30m."""
    from prometheus_client.parser import text_string_to_metric_families

    target = {"job": "mcptemplate", "instance": "mcptemplate-0:9464"}
    series = [{"series": 'up{job="mcptemplate", instance="mcptemplate-0:9464"}', "values": "1x120"}]
    for fam in text_string_to_metric_families(metrics_text):
        for s in fam.samples:
            if s.name.endswith("_created"):
                continue
            labels = {**s.labels, **target}
            sel = ", ".join(f"{k}={json.dumps(v)}" for k, v in sorted(labels.items()))
            cumulative = fam.type in ("counter", "histogram", "summary")
            v = s.value
            values = f"0+{v:g}x120" if cumulative else f"{v:g}x120"
            series.append({"series": f"{s.name}{{{sel}}}", "values": values})
    return series


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="build/dashcheck")
    ap.add_argument("--promtool", help="command to run promtool, e.g. 'promtool' or a docker run prefix")
    args = ap.parse_args()

    dashboard = json.loads(DASHBOARD.read_text())
    errors = check_structure(dashboard)
    for e in errors:
        print(f"STRUCTURE: {e}")
    queries = collect_queries(dashboard)
    print(f"structure: {'FAILED' if errors else 'ok'} ({len(dashboard['panels'])} panels, {len(queries)} queries)")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rules = {"groups": [{"name": "dashboard_queries", "rules": [
        {"record": f"dashboard:q{i}", "expr": substitute(q)} for i, (_, q) in enumerate(queries)]}]}
    (out / "queries.rules.yml").write_text(yaml.safe_dump(rules, sort_keys=False, width=1000))
    (out / "queries.index.txt").write_text("\n".join(f"q{i}: {name}" for i, (name, _) in enumerate(queries)))

    test = {"rule_files": [], "evaluation_interval": "15s", "tests": [{
        "interval": "15s",
        "input_series": to_input_series(live_metrics_sample()),
        "promql_expr_test": [
            {"expr": f"count({substitute(q)}) > bool 0", "eval_time": "20m",
             "exp_samples": [{"labels": "{}", "value": 1}]}
            for _, q in queries],
    }]}
    (out / "queries.test.yml").write_text(yaml.safe_dump(test, sort_keys=False, width=1000))
    print(f"wrote {out}/queries.rules.yml, queries.test.yml (query names in queries.index.txt)")

    if args.promtool:
        cmd = shlex.split(args.promtool)
        for sub in (["check", "rules", "queries.rules.yml"], ["test", "rules", "queries.test.yml"]):
            r = subprocess.run(cmd + sub, cwd=out if not args.promtool.startswith("docker") else None)
            if r.returncode:
                print(f"promtool {' '.join(sub)} FAILED (map qN to panels with queries.index.txt)")
                return 1
        print("promtool: all dashboard queries are valid and return data")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
