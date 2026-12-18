# Extending

Almost all customization happens in **toolkits**. A specialized server is a config file that
lists which toolkits to load and what options to give them. This guide walks through a real
toolkit, then covers testing, packaging, shipping, and the lower-level extension points.

* [How a toolkit works](#how-a-toolkit-works)
* [Tutorial: an uptime-check toolkit](#tutorial-an-uptime-check-toolkit)
* [Toolkit reference](#toolkit-reference)
* [Designing good tools for agents](#designing-good-tools-for-agents)
* [Testing a toolkit](#testing-a-toolkit)
* [Loading a toolkit](#loading-a-toolkit) (import path or plugin package)
* [Shipping it in the container](#shipping-it-in-the-container)
* [Specialized deployments](#specialized-deployments)
* [Lower-level extension points](#lower-level-extension-points)

## How a toolkit works

At startup, mcptemplate reads `toolkits:` from the config and, for each enabled entry:

1. resolves the class (an entry-point name like `kv`, or an import path like `pkg.mod:Class`),
2. creates an instance and calls `register(mcp, ctx)` once, where the toolkit adds its tools,
3. enters each toolkit's optional `lifespan(ctx)` when the server starts, and exits it on shutdown,
4. calls each toolkit's `ready()` on every `/readyz` probe.

Tools are plain Python functions with type hints and a docstring. The MCP SDK turns the
signature into a JSON schema and the docstring into the description the agent reads.

## Tutorial: an uptime-check toolkit

The complete code is in [`examples/uptime_toolkit.py`](../examples/uptime_toolkit.py), with tests
in [`tests/test_example_uptime.py`](../tests/test_example_uptime.py). It lets agents check whether
homelab services respond, and add new services to watch.

### 1. The class and its options

```python
class UptimeToolkit(Toolkit):
    name = "uptime"                                   # used for data dir, logger, metrics scope
    description = "HTTP uptime checks for named services"   # shown by `mcptemplate toolkits`

    def __init__(self) -> None:
        self.client: httpx.AsyncClient | None = None
        self.targets: dict[str, str] = {}

    def register(self, mcp: MCPServer, ctx: ToolkitContext) -> None:
        timeout = float(ctx.options.get("timeout", 3.0))
        state_file = ctx.data_dir / "targets.json"
        self.targets = dict(ctx.options.get("targets", {}))
        if state_file.exists():
            self.targets.update(json.loads(state_file.read_text()))
```

`ctx.options` is the `options:` block from config:

```yaml
toolkits:
  - name: examples.uptime_toolkit:UptimeToolkit
    options:
      timeout: 3
      targets:
        nas: http://192.168.1.10:5000
        homeassistant: http://192.168.1.30:8123/api/
```

`ctx.data_dir` is `<data_dir>/uptime/`: created for you, private to this toolkit, and persistent
(on the PersistentVolume in Kubernetes).

### 2. Tools

```python
        @mcp.tool()
        @requires_scope("read")
        async def check(target: str) -> dict[str, Any]:
            """Check whether a named service responds over HTTP. A 5xx response or no answer
            counts as down. Use list_targets to see the names."""
            if target not in self.targets:
                raise ToolError(f"Unknown target {target!r}. Known: {sorted(self.targets)}")
            return await probe(target)

        @mcp.tool()
        @requires_scope("write")
        def add_target(name: str, url: str) -> str:
            """Add (or replace) a named service to check. Persists across restarts."""
            if not url.startswith(("http://", "https://")):
                raise ToolError("url must start with http:// or https://")
            ...
```

Things to notice:

* **Decorator order:** `@mcp.tool()` on top, `@requires_scope(...)` directly under it.
* **`ToolError`** returns a normal tool error with your message, so the agent can correct
  itself ("Known: ['nas', ...]"). Any other exception reaches the agent as a generic
  "Error executing tool" and is logged with a traceback. Reserve those for real bugs.
* **Return types:** dicts, lists and Pydantic models become structured output the agent can
  parse. Strings become text.
* **Sync or async:** the SDK runs sync tools in a worker thread, so blocking I/O is fine there.
  In `async def` tools, never block; use async clients.
* **Scopes:** `check` needs `read`, `add_target` needs `write`. `admin` implies every scope.
  With `auth.mode: none` or stdio, the caller is a local principal holding `admin`.

### 3. A shared resource with `lifespan`

```python
    def lifespan(self, ctx: ToolkitContext):
        @asynccontextmanager
        async def run():
            async with httpx.AsyncClient(follow_redirects=True) as client:
                self.client = client
                yield client
            self.client = None
        return run()
```

`lifespan` returns an async context manager. It's entered at server startup, in config order,
and exited in reverse on shutdown. Use it for connection pools, API clients, and background
tasks. The yielded value is also stored in `ctx.extras["uptime"]`, so another toolkit can reuse it.

### 4. Readiness

```python
    async def ready(self) -> bool:
        return self.client is not None
```

`/readyz` returns 503 while any toolkit reports `False`, and Kubernetes keeps the pod out of
the Service until then. Check what your tools actually depend on, and keep it fast (it runs on
every probe). Exceptions count as "not ready" and are logged.

### 5. Telemetry

The toolkit records a latency histogram and a counter, and wraps each probe in a span. That's
covered in [Extending monitoring](extending-monitoring.md#tutorial-instrumenting-the-uptime-toolkit).

## Toolkit reference

### `Toolkit` (subclass it)

| Member | Required | Purpose |
|---|---|---|
| `name: ClassVar[str]` | yes | short unique id; names the data dir, logger and metrics scope |
| `description: ClassVar[str]` | no | one line, shown by `mcptemplate toolkits` |
| `register(self, mcp, ctx)` | yes | add tools/resources/prompts to `mcp` |
| `lifespan(self, ctx)` | no | return an async context manager for setup/teardown, or `None` |
| `async ready(self) -> bool` | no | readiness check for `/readyz`, default `True` |

### `ToolkitContext`

| Field | Type | Notes |
|---|---|---|
| `settings` | `Settings` | the full effective config (read-only by convention) |
| `options` | `dict` | this entry's `options:` from config |
| `data_dir` | `Path` | `<data_dir>/<toolkit name>/`, created for you |
| `logger` | `Logger` | `mcptemplate.toolkit.<name>`; JSON in the k8s profile |
| `extras` | `dict` | shared by all toolkits; filled with lifespan results under each toolkit's name |
| `meter` | OTel `Meter` | create counters, histograms, gauges ([guide](extending-monitoring.md)) |
| `tracer` | OTel `Tracer` | create spans |

### Helpers (`from mcptemplate import ...`)

| Helper | Purpose |
|---|---|
| `requires_scope("write")` | decorator: refuse the call unless the caller holds the scope (or `admin`) |
| `current_principal()` | the caller: `.name` (the token's name) and `.scopes`; `.has(scope)` |
| `ToolError` (`mcp.server.mcpserver.exceptions`) | an expected failure, shown to the agent with your message |

### Resources and prompts

Toolkits can add MCP **resources** (data the client can read) and **prompts** (reusable
templates) with the SDK's decorators:

```python
@mcp.resource("template://uptime/targets", mime_type="application/json")
def targets_resource() -> dict:
    """Configured uptime targets."""
    return self.targets

@mcp.prompt()
def investigate(target: str) -> str:
    """Prompt template for investigating an outage."""
    return f"'{target}' looks down. Run check on it, then check_all, and summarize what's affected."
```

See `toolkits/system.py` and `examples/homelab_toolkit.py` for working examples.

## Designing good tools for agents

* **Name and describe for the model.** The docstring is all the agent knows. Say what the tool
  does, what the arguments mean, what comes back, and when to use it instead of a similar tool.
* **Prefer allowlists to open-ended power.** The tutorial only probes *named* targets, so the
  server can't be turned into a port scanner. Never expose arbitrary shell commands, file paths
  or URLs without a strong reason and a scope guarding them.
* **Split read and write.** Put state-changing tools behind `write` (or a custom scope such as
  `homeassistant:control`) so most agents can get read-only tokens.
* **Keep outputs small and structured.** Return the fields an agent needs, not raw API payloads.
  Large outputs cost the agent context and money.
* **Make failures actionable.** `ToolError("Unknown target 'naz'. Known: ['nas', 'router']")`
  lets the agent fix its own mistake.
* **Make writes idempotent** where you can (`add_target` replaces rather than duplicates), since
  agents retry.
* **Keep secrets out of config.** `options` usually lives in a ConfigMap. Read secrets from
  environment variables fed by a Kubernetes Secret, and put the *variable name* in `options`.

## Testing a toolkit

Use the SDK's in-process client: no network, no server process, and it exercises real schema
generation and error handling. This pattern comes from `tests/test_example_uptime.py`:

```python
from mcp import Client
from mcptemplate.app import build_server
from mcptemplate.config import ToolkitEntry

async def test_check_up_and_down(settings, fake_service):        # `settings` comes from conftest.py
    settings.toolkits = [ToolkitEntry(
        name="examples.uptime_toolkit:UptimeToolkit",
        options={"targets": {"good": f"{fake_service}/ok", "bad": f"{fake_service}/broken"}})]
    async with Client(build_server(settings).mcp) as c:           # runs lifespan too
        good = (await c.call_tool("check", {"target": "good"})).structured_content
        assert good["up"] is True
        unknown = await c.call_tool("check", {"target": "nope"})
        assert unknown.is_error and "Known:" in unknown.content[0].text
```

* `result.structured_content` holds the structured result. A tool returning a plain `dict`
  comes back as that dict. Other return types (lists, scalars, `dict | None`) are wrapped as
  `{"result": ...}`.
* `result.is_error` / `result.content[0].text` show errors.
* Testing scopes needs real identities, so use the `live_server` fixture plus a token client
  (see `client_for` in `tests/test_http.py`).
* Test persistence by building the server twice with the same `settings` (same data dir).

## Loading a toolkit

### By import path (no packaging)

```yaml
toolkits:
  - name: my_tools.weather:WeatherToolkit
    options: {station_url: http://192.168.1.50}
```

The module must be importable: installed, or on `PYTHONPATH` (`PYTHONPATH=/app` in a container).

### As a plugin package (recommended once stable)

Put the toolkit in its own package and register an entry point:

```toml
# pyproject.toml of your package
[project]
name = "homelab-tools"
version = "0.1.0"
dependencies = ["mcptemplate>=0.1", "httpx>=0.27"]

[project.entry-points."mcptemplate.toolkits"]
uptime = "homelab_tools.uptime:UptimeToolkit"
weather = "homelab_tools.weather:WeatherToolkit"
```

After `pip install homelab-tools`, `mcptemplate toolkits` lists them and config can use short names:

```yaml
toolkits:
  - name: uptime
    options: {targets: {nas: http://192.168.1.10:5000}}
```

### Disabling without deleting

```yaml
  - name: kv
    enabled: false
```

## Shipping it in the container

Build a thin image on top of the published one. It keeps the entrypoint, user and ports:

```dockerfile
FROM ghcr.io/<owner>/mcptemplate:0.1.0
USER root
RUN pip install --no-cache-dir homelab-tools==0.1.0
# or, for a local package:  COPY . /src && pip install --no-cache-dir /src
USER 10001
```

Then change `image:` in your Deployment and add your toolkits to the ConfigMap. If a toolkit
needs secrets, add them to the container as environment variables from a Secret:

```yaml
          env:
            - name: HA_TOKEN
              valueFrom: {secretKeyRef: {name: homeassistant, key: token}}
```

## Specialized deployments

The same image becomes different servers depending only on configuration:

| Server | Profile | Toolkits | Tokens |
|---|---|---|---|
| `homelab-mcp` (a box at home) | local | system, uptime, homeassistant | per agent, read + write |
| `ops-mcp` (cluster) | k8s | system, a read-only cluster toolkit | ops agent only, `admin` |
| `scratch-mcp` (cluster) | k8s | system, kv | every agent, read + write |

For each one, copy `deploy/k8s/mcptemplate.yaml`, change the names, the ConfigMap `toolkits:` and
the token Secret. Agents connect to the servers they need, each with its own token. Small
focused servers make it easier to reason about what an agent can do.

## Lower-level extension points

Reach for these only when a toolkit can't do the job.

### Swap a storage backend

The `kv` toolkit talks to a `KVBackend` protocol (`get`, `put`, `cas`, `delete`, `list`,
`counts`, `ping`) with a SQLite implementation. A Redis or Postgres implementation removes the
single-replica limit (see [Operations](operations.md#scaling)). Do the compare-and-set
atomically (Redis `WATCH`/`MULTI` or a Lua script; Postgres `UPDATE ... WHERE value = $expected`).

### Replace authentication

Everything lives in `auth.py`. Tools only ever see the SDK's `AccessToken` (through
`current_principal()`), so you can replace static tokens with JWTs from an identity provider
(for example Keycloak or Authentik in your cluster) without touching toolkits. Write a
middleware that verifies the JWT, then sets `scope["user"] = AuthenticatedUser(AccessToken(...,
client_id=<subject>, scopes=<roles>))`, the same way `StaticTokenAuthMiddleware` does. The
SDK's `TokenVerifier` / `AuthSettings` support full OAuth if you need it.

### Cross-cutting MCP middleware

Middleware wraps every MCP request: useful for audit logs, per-agent rate limits, or quotas.

```python
from mcp.server.context import CallNext, HandlerResult, ServerMiddleware, ServerRequestContext
from mcptemplate import current_principal

class AuditMiddleware(ServerMiddleware):
    async def __call__(self, ctx: ServerRequestContext, call_next: CallNext) -> HandlerResult:
        if ctx.method == "tools/call":
            log.info("audit principal=%s tool=%s", current_principal().name, ctx.params.get("name"))
        return await call_next(ctx)
```

To add it, embed mcptemplate in your own entry point (below) and append it to `server.mcp.middleware`.
The SDK marks this interface as provisional in 2.x.

### Embedding: your own entry point

```python
import uvicorn
from mcptemplate import load_settings, logs, telemetry
from mcptemplate.app import build_http_app, build_server
from mcptemplate.discovery import advertise

settings = load_settings("config.yaml")
logs.configure(settings.log_level, settings.log_format)
telemetry.setup(settings)
telemetry.start_prometheus_server(settings)   # only acts if observability.prometheus.port is set
server = build_server(settings)
server.mcp.middleware.append(AuditMiddleware())

@server.mcp.custom_route("/version", methods=["GET"])   # extra unauthenticated HTTP route
async def version(_request):
    from starlette.responses import JSONResponse
    return JSONResponse({"version": "custom-1"})

with advertise(settings):
    uvicorn.run(build_http_app(server), host=settings.http.host, port=settings.http.port, log_config=None)
```

mcptemplate's auth middleware wraps the whole app, so routes added with `custom_route` **require a
bearer token** like `/mcp` does, even though the SDK's docs describe custom routes as
unauthenticated. To make one public, add its path to `PUBLIC_PATHS` in `auth.py`, and only do
that if it's genuinely public.

### Add a profile

Profiles are entries in `PROFILE_DEFAULTS` (`config.py`). For example, a Raspberry Pi profile:

```python
"edge": {
    "log_format": "json",
    "http": {"host": "0.0.0.0", "stateless": True},
    "discovery": {"enabled": True},
    "observability": {"traces_sample_ratio": 0.1},
},
```

Also add `"edge"` to the `Profile` literal and to the `--profile` choices in `cli.py`.
