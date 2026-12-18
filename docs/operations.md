# Operations

Running mcptemplate day to day: deploying, configuring, managing tokens, connecting agents,
upgrading, scaling, backing up and troubleshooting.

* [Deploying to Kubernetes](#deploying-to-kubernetes)
* [Running on a LAN host](#running-on-a-lan-host)
* [Connecting agents](#connecting-agents)
* [Configuration reference](#configuration-reference)
* [Tokens and scopes](#tokens-and-scopes)
* [Network security](#network-security)
* [Upgrades](#upgrades)
* [Scaling](#scaling)
* [Data, backup and restore](#data-backup-and-restore)
* [Troubleshooting](#troubleshooting)
* [Operational checklist](#operational-checklist)

## Deploying to Kubernetes

`deploy/k8s/mcptemplate.yaml` holds a Namespace, ConfigMap, PVC, Deployment, Service and Ingress.

```bash
# 1. Tokens (never commit tokens.yaml)
mcptemplate token --name planner --scopes read,write >  tokens.yaml
mcptemplate token --name ops     --scopes admin      >> tokens.yaml
kubectl create namespace mcp
kubectl -n mcp create secret generic mcptemplate-tokens --from-file=tokens.yaml

# 2. Edit deploy/k8s/mcptemplate.yaml: image, Ingress host, http.allowed_hosts, toolkits
kubectl apply -f deploy/k8s/mcptemplate.yaml

# 3. Monitoring (Prometheus Operator / kube-prometheus-stack)
kubectl apply -f deploy/k8s/monitoring.yaml -f deploy/k8s/grafana-dashboard.yaml

# 4. Verify
kubectl -n mcp rollout status deploy/mcptemplate
kubectl -n mcp port-forward svc/mcptemplate 8765 &
curl -s localhost:8765/readyz          # {"ready":true,"checks":{"system":true,"kv":true}}
```

The Deployment runs as UID 10001 with a read-only root filesystem, no capabilities, and the
`RuntimeDefault` seccomp profile. Requests are 50m CPU / 96Mi memory, with a 256Mi memory
limit. Pod name, namespace and node are passed in through the Downward API, so they appear in
`host_info`, `target_info` and traces.

### Pulling from GHCR

CI publishes to `ghcr.io/<owner>/<repo>`, which starts out private. Either make the package
public (*GitHub → Packages → Package settings → Change visibility*), or add a pull secret:

```bash
kubectl -n mcp create secret docker-registry ghcr \
  --docker-server=ghcr.io --docker-username=<github-user> --docker-password=<PAT with read:packages>
```

and add `imagePullSecrets: [{name: ghcr}]` to the pod spec.

## Running on a LAN host

```bash
sudo useradd --system --home /var/lib/mcptemplate mcptemplate
sudo python3 -m venv /opt/mcptemplate && sudo /opt/mcptemplate/bin/pip install "mcptemplate[lan] @ git+https://github.com/<owner>/<repo>"
sudo install -d -m 750 -o mcptemplate /etc/mcptemplate
sudo cp config/local.yaml /etc/mcptemplate/config.yaml       # edit: allowed_hosts, tokens_file, toolkits
/opt/mcptemplate/bin/mcptemplate token --name planner | sudo tee /etc/mcptemplate/tokens.yaml >/dev/null
sudo chown mcptemplate /etc/mcptemplate/tokens.yaml && sudo chmod 600 /etc/mcptemplate/tokens.yaml
```

In `/etc/mcptemplate/config.yaml`, use absolute paths: `data_dir: /var/lib/mcptemplate` and
`auth.tokens_file: /etc/mcptemplate/tokens.yaml`. Relative paths resolve against the working directory.

`/etc/systemd/system/mcptemplate.service`:

```ini
[Unit]
Description=mcptemplate MCP server
After=network-online.target
Wants=network-online.target

[Service]
User=mcptemplate
ExecStart=/opt/mcptemplate/bin/mcptemplate serve --config /etc/mcptemplate/config.yaml
Restart=on-failure
StateDirectory=mcptemplate
# hardening
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/var/lib/mcptemplate

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now mcptemplate
journalctl -u mcptemplate -f
```

The local profile announces the server on the LAN over mDNS (`_mcp._tcp.local.`). Find
servers from any machine with `mcptemplate discover`. mDNS needs UDP 5353 open on the host firewall.

## Connecting agents

| Where the agent runs | URL |
|---|---|
| same machine, agent launches the server | stdio: command `mcptemplate serve --stdio` (no token) |
| LAN | `http://<host or IP>:8765/mcp` |
| inside the cluster | `http://mcptemplate.mcp.svc:8765/mcp` |
| LAN → cluster | `http://<ingress host>/mcp` (put TLS on the Ingress for anything beyond a trusted LAN) |

Every HTTP request needs `Authorization: Bearer <token>`. Most MCP clients take headers in
their server config. With the Python SDK:

```python
import httpx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

http = httpx.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"})
async with Client(streamable_http_client("http://mcptemplate.mcp.svc:8765/mcp", http_client=http)) as c:
    print(await c.call_tool("whoami", {}))
```

`whoami` is the quickest end-to-end check: it shows the name and scopes the server sees for
that token.

## Configuration reference

Sources, highest priority first: **environment variables** (`MCPTEMPLATE_` prefix, `__` between
levels) > **YAML file** (`--config` or `MCPTEMPLATE_CONFIG`) > **profile defaults**. Print the
effective result with `mcptemplate config --config <file>` (secrets masked).

| Key | Default | local / k8s profile | Notes |
|---|---|---|---|
| `profile` | `local` | | `local` or `k8s`; also `--profile` |
| `name` | `mcptemplate` | | server name; `service_name` in telemetry |
| `instructions` | none | | text sent to agents at connect time: how to use this server |
| `transport` | `http` | | `http` or `stdio` (`--stdio`) |
| `log_level` | `INFO` | | |
| `log_format` | `text` | text / json | |
| `data_dir` | `./data` | `./data` / `/data` | toolkit data lives in `<data_dir>/<toolkit>/` |
| `http.host` | `127.0.0.1` | `0.0.0.0` / `0.0.0.0` | |
| `http.port` | `8765` | | also `--port` |
| `http.path` | `/mcp` | | |
| `http.stateless` | `false` | false / true | true: no per-client sessions in memory, so any replica can serve any request |
| `http.json_response` | `false` | | JSON responses instead of SSE streams |
| `http.allowed_hosts` | `[]` | | Host-header allowlist; `host:*` wildcards the port only |
| `http.allowed_origins` | `[]` | | Origin allowlist (browser clients) |
| `auth.mode` | `static` | | `static` (tokens) or `none` |
| `auth.tokens` | `[]` | | inline list of `{name, token, scopes}`; prefer `tokens_file` |
| `auth.tokens_file` | none | — / `/etc/mcptemplate/tokens.yaml` | YAML list of tokens; skipped if the file doesn't exist |
| `auth.allowed_networks` | `[]` | | client CIDR allowlist; empty = any |
| `discovery.enabled` | `false` | true / false | mDNS advertisement |
| `discovery.service_name` | `name` | | |
| `discovery.advertise_address` | auto | | LAN IP to advertise |
| `observability.*` | | | see [Monitoring → Configuration](monitoring.md#configuration) |
| `toolkits` | `[system, kv]` | | list of `{name, enabled, options}` |

Environment examples:

```bash
MCPTEMPLATE_HTTP__PORT=9000
MCPTEMPLATE_LOG_LEVEL=DEBUG
MCPTEMPLATE_HTTP__ALLOWED_HOSTS='["mcp.lan:*", "192.168.1.20:*"]'     # lists and objects as JSON
MCPTEMPLATE_AUTH__TOKENS='[{"name": "ci", "token": "...", "scopes": ["read"]}]'
MCPTEMPLATE_OBSERVABILITY__OTLP__ENDPOINT=http://otel-collector:4318
```

Configuration is read **once at startup**. Restart to apply changes:
`kubectl -n mcp rollout restart deploy/mcptemplate` or `systemctl restart mcptemplate`.

## Tokens and scopes

Each agent (or group of agents) gets its own named token. The **name** is what you see in
logs, in `whoami`, and in the `mcp_client_principal` metric label.

| Scope | Grants |
|---|---|
| `read` | read-only tools (`kv_get`, `kv_list`, uptime `check`, ...) |
| `write` | state-changing tools (`kv_put`, `kv_delete`, `add_target`, ...) |
| `admin` | everything (implies all scopes) |
| custom (e.g. `homeassistant:control`) | whatever toolkits check for with `requires_scope("...")` |

Tools without `requires_scope` are open to any authenticated caller.

**Issue:** `mcptemplate token --name <agent> --scopes read,write` prints a YAML entry with a random
256-bit token. Append it to `tokens.yaml`.

**Update the Secret** (Kubernetes) after editing `tokens.yaml`:

```bash
kubectl -n mcp create secret generic mcptemplate-tokens --from-file=tokens.yaml \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n mcp rollout restart deploy/mcptemplate      # tokens are loaded at startup
```

**Rotate without downtime:** add a second entry with the **same name** and a new token,
apply and restart, switch the agent to the new token, then remove the old entry and restart
again. Both tokens work in between, and metrics continue under the same name.

**Revoke:** delete the entry, apply, restart. Requests with the old token get 401
(`mcptemplate_auth_failures_total{reason="invalid_token"}`).

Tokens are compared in constant time, never logged, and masked in `mcptemplate config` output.

## Network security

Layers, outermost first:

1. **Network reachability.** On a LAN host, firewall port 8765 to your subnets. In Kubernetes,
   add a NetworkPolicy that only lets in the Ingress controller and the namespaces of your
   agents, plus Prometheus on 9464.
2. **TLS.** mcptemplate serves plain HTTP. Terminate TLS at the Ingress (cert-manager) or a
   reverse proxy. Use plain HTTP only on a network you trust.
3. **Host-header allowlist** (`http.allowed_hosts`). Blocks DNS-rebinding attacks from web
   pages. List every name and IP agents use. The server logs a warning at startup if it binds a
   non-loopback address without one.
4. **Client IP allowlist** (`auth.allowed_networks`).
5. **Bearer tokens and scopes.**

> **Client IPs behind a proxy (k8s profile):** the k8s profile trusts `X-Forwarded-For` from
> any source, so the Ingress's client IP reaches `auth.allowed_networks`. A client that can
> reach the pod directly could set that header itself. In Kubernetes, enforce source
> restrictions with a NetworkPolicy, and treat `allowed_networks` as a convenience there. To
> trust only your Ingress controller, change `forwarded_allow_ips` in `cli.py` to its pod CIDR.

## Upgrades

1. Read the release's changes. For MCP SDK bumps, check that the tests and smoke test passed in CI.
2. Change the image tag in the Deployment (or `pip install -U` on a LAN host).
3. `kubectl apply -f deploy/k8s/mcptemplate.yaml && kubectl -n mcp rollout status deploy/mcptemplate`.

The Deployment uses the `Recreate` strategy (required by the single `ReadWriteOnce` volume):
the old pod stops before the new one starts, giving a few seconds of downtime. Agents should
retry failed calls. With `http.stateless: true` (k8s default) they just continue. With stateful
sessions (local profile), clients reconnect and run the handshake again.

**Roll back:** `kubectl -n mcp rollout undo deploy/mcptemplate`. Data on the volume is left as it is.
If a future release changes the kv schema, its notes will say whether rolling back needs a restore.

## Scaling

| Component | Can it run multiple replicas? |
|---|---|
| HTTP layer | yes, with `http.stateless: true` (k8s default) |
| `system` toolkit | yes |
| `kv` toolkit (SQLite) | **no**: one writer on a `ReadWriteOnce` volume |
| your toolkits | yes, if they keep no local state, or keep it in shared storage |

To scale out: implement `KVBackend` on Redis or Postgres (see
[Extending](extending.md#swap-a-storage-backend)), or move kv to its own single-replica server
and run your other toolkits in a scalable Deployment. Then raise `replicas`, switch the strategy
to `RollingUpdate` (zero-downtime upgrades), and drop the PVC.

One replica handles homelab-scale traffic comfortably. Watch *CPU*, *Memory* and *Tool p95*
on the dashboard before scaling.

## Data, backup and restore

Persistent data lives in `data_dir` (`/data` on the PVC in Kubernetes):

| Path | Contents |
|---|---|
| `kv/kv.sqlite3` (+ `-wal`, `-shm`) | the kv store (SQLite in WAL mode) |
| `<toolkit>/...` | other toolkits' files (e.g. `uptime/targets.json`) |

**Back up the kv store** with SQLite's online backup API. It's safe while the server is running:

```bash
kubectl -n mcp exec deploy/mcptemplate -- python -c "
import sqlite3; src = sqlite3.connect('/data/kv/kv.sqlite3'); dst = sqlite3.connect('/data/kv-backup.sqlite3')
src.backup(dst); dst.close()"
kubectl -n mcp cp "$(kubectl -n mcp get pod -l app=mcptemplate -o name | cut -d/ -f2)":/data/kv-backup.sqlite3 ./kv-backup.sqlite3
kubectl -n mcp exec deploy/mcptemplate -- rm /data/kv-backup.sqlite3
```

(The root filesystem is read-only, so the backup is written to `/data` first.) On a LAN host,
run the same Python against `/var/lib/mcptemplate/kv/kv.sqlite3`. For scheduled backups, use your
volume snapshot tooling (e.g. Velero, or CSI snapshots) or a CronJob running the command above.

**Restore:**

```bash
POD=$(kubectl -n mcp get pod -l app=mcptemplate -o name | cut -d/ -f2)
kubectl -n mcp cp ./kv-backup.sqlite3 "$POD":/data/kv-restore.sqlite3
kubectl -n mcp exec "$POD" -- python -c "
import sqlite3; src = sqlite3.connect('/data/kv-restore.sqlite3'); dst = sqlite3.connect('/data/kv/kv.sqlite3')
src.backup(dst); dst.close()"
kubectl -n mcp exec "$POD" -- rm /data/kv-restore.sqlite3
kubectl -n mcp rollout restart deploy/mcptemplate
```

Do it when agents are quiet: the restore replaces the whole database.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `401 {"error": "missing bearer token"}` | client sends no `Authorization` header | configure the header in the agent's MCP client |
| `401 {"error": "invalid token"}` | wrong or revoked token, or the server wasn't restarted after a token change | check the token; `rollout restart` after Secret changes |
| `403 {"error": "client address not allowed"}` | client IP outside `auth.allowed_networks` | add its CIDR; behind a proxy, see [Network security](#network-security) |
| `421 Misdirected Request` / "Invalid Host header" in logs | the host the agent uses isn't in `http.allowed_hosts` | add it exactly, e.g. `mcp.lan:*` or `192.168.1.20:*` (only the port can be wildcarded) |
| tool result says `lacks scope 'write'` | token lacks the scope | issue a token with the scope, or call a read-only tool |
| tool result "Error executing tool X" | unexpected exception in the tool | find the traceback in the logs (`mcptemplate.toolkit.<name>`); raise `ToolError` for expected failures |
| `/readyz` returns 503 | a toolkit's `ready()` is false; the JSON shows which | check that toolkit's dependency (e.g. kv database, external API) |
| pod crash-loops at start | bad YAML, unknown toolkit name, missing env secret | `kubectl logs --previous`; `mcptemplate config --config <file>` and `mcptemplate toolkits` locally |
| `LookupError: No toolkit named 'x'` | plugin not installed or misspelled | `mcptemplate toolkits` lists installed names; import paths need `module:Class` |
| every request refused although tokens look right | `auth.mode: static` but no tokens loaded (startup warning "no tokens are configured") | check `tokens_file` path and Secret mount; it's skipped silently if missing |
| no metrics in Prometheus | wrong port (9464 in k8s), selector label mismatch, or `observability.enabled: false` | `curl <pod>:9464/metrics`; check the ServiceMonitor `release` label |
| no traces | no OTLP endpoint set, or wrong protocol (it speaks HTTP/4318, not gRPC/4317) | set `observability.otlp.endpoint`; look for exporter warnings in the logs |
| `mcptemplate discover` finds nothing | mDNS blocked, different subnet/VLAN, or discovery disabled | open UDP 5353; mDNS doesn't cross routers without a reflector |
| agent gets disconnected through the Ingress | proxy buffering or short read timeouts | keep `proxy-buffering: off` and a long `proxy-read-timeout` (set in the manifest) |

More detail: `MCPTEMPLATE_LOG_LEVEL=DEBUG` logs SDK and transport internals. Turn it off afterwards.

## Operational checklist

Before relying on a deployment:

- [ ] `http.allowed_hosts` lists every name agents use, and the startup log has no DNS-rebinding warning
- [ ] each agent has its own token, with the fewest scopes it needs
- [ ] `tokens.yaml` exists only in the Secret (or a `chmod 600` file), never in git
- [ ] TLS at the Ingress, or the network is genuinely trusted
- [ ] NetworkPolicy (k8s) or a firewall (LAN) limits who can reach 8765 and 9464
- [ ] Prometheus is scraping (`up{job="mcptemplate"} == 1`), alerts are loaded, the dashboard has data
- [ ] alert routing reaches you (fire a test alert)
- [ ] kv backups are scheduled, and you've done a test restore
- [ ] image tag pinned to a version, not `latest`
