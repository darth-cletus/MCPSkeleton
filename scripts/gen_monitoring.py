#!/usr/bin/env python3
"""Regenerate the Kubernetes monitoring manifests from their single sources of truth:

  deploy/observability/alerts.yml                      -> deploy/k8s/monitoring.yaml
  deploy/observability/grafana/mcptemplate-dashboard.json -> deploy/k8s/grafana-dashboard.yaml

so docker-compose and the cluster always share the same alerts and dashboard.
CI fails (--check) if a generated file is out of date."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
HEADER = """\
# For clusters running the Prometheus Operator (e.g. kube-prometheus-stack).
# The `release: prometheus` label must match your Prometheus' serviceMonitorSelector /
# ruleSelector (kube-prometheus-stack uses the Helm release name).
# Without the operator, the pod annotations in mcptemplate.yaml are enough for annotation-based
# scraping (then adjust `job="mcptemplate"` in the MCPTemplateDown alert to your scrape job name).
# GENERATED from deploy/observability/alerts.yml - edit that file, then run scripts/gen_monitoring.py
"""


DASHBOARD_HEADER = """\
# Grafana dashboard as a ConfigMap. kube-prometheus-stack's Grafana sidecar picks up any
# ConfigMap labelled grafana_dashboard="1" (in its watched namespaces, or all with
# grafana.sidecar.dashboards.searchNamespace=ALL). Otherwise import the JSON in Grafana's UI.
# GENERATED from deploy/observability/grafana/mcptemplate-dashboard.json - edit that file
# (or export from Grafana over it), then run scripts/gen_monitoring.py
"""


def render_dashboard() -> str:
    dashboard = (ROOT / "deploy/observability/grafana/mcptemplate-dashboard.json").read_text()
    cm = {"apiVersion": "v1", "kind": "ConfigMap",
          "metadata": {"name": "mcptemplate-grafana-dashboard", "namespace": "mcp",
                       "labels": {"grafana_dashboard": "1"},
                       "annotations": {"grafana_folder": "mcptemplate"}},
          "data": {"mcptemplate-dashboard.json": dashboard}}
    return DASHBOARD_HEADER + "---\n" + yaml.safe_dump(cm, sort_keys=False, width=10_000)


def render() -> str:
    alerts = yaml.safe_load((ROOT / "deploy/observability/alerts.yml").read_text())
    meta = {"name": "mcptemplate", "namespace": "mcp", "labels": {"release": "prometheus"}}
    docs = [
        {"apiVersion": "monitoring.coreos.com/v1", "kind": "ServiceMonitor", "metadata": meta,
         "spec": {"selector": {"matchLabels": {"app": "mcptemplate"}},
                  "endpoints": [{"port": "metrics", "interval": "30s"}]}},
        {"apiVersion": "monitoring.coreos.com/v1", "kind": "PrometheusRule", "metadata": meta, "spec": alerts},
    ]
    return HEADER + "---\n" + yaml.safe_dump_all(docs, sort_keys=False, explicit_start=False)


if __name__ == "__main__":
    import sys

    targets = {ROOT / "deploy/k8s/monitoring.yaml": render(),
               ROOT / "deploy/k8s/grafana-dashboard.yaml": render_dashboard()}
    if "--check" in sys.argv:
        stale = [p.name for p, text in targets.items() if not p.exists() or p.read_text() != text]
        sys.exit(f"stale: {', '.join(stale)} - run scripts/gen_monitoring.py" if stale else 0)
    for path, text in targets.items():
        path.write_text(text)
        print(f"wrote {path}")
