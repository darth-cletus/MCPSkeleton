"""Command line:

    mcptemplate serve [--profile local|k8s] [--config file.yaml] [--stdio]
    mcptemplate token [--name NAME] [--scopes read,write]   # mint a token entry
    mcptemplate toolkits                                     # list installed toolkits
    mcptemplate discover                                     # find servers on the LAN
    mcptemplate config [--profile ...] [--config ...]        # print effective config
"""

from __future__ import annotations

import argparse
import secrets
import sys

import yaml

from mcptemplate import logs
from mcptemplate.config import load_settings


def cmd_serve(args: argparse.Namespace) -> None:
    settings = load_settings(args.config, args.profile)
    if args.stdio:
        settings.transport = "stdio"
    if args.port:
        settings.http.port = args.port
    logs.configure(settings.log_level, settings.log_format)

    from mcptemplate import telemetry
    from mcptemplate.app import build_http_app, build_server
    from mcptemplate.discovery import advertise

    telemetry.setup(settings)
    telemetry.start_prometheus_server(settings)  # only if observability.prometheus.port is set
    server = build_server(settings)
    if settings.transport == "stdio":
        # Single trusted local client (e.g. a desktop agent launching us as a subprocess).
        server.mcp.run("stdio")
        return

    import uvicorn

    app = build_http_app(server)
    with advertise(settings):
        uvicorn.run(
            app, host=settings.http.host, port=settings.http.port,
            log_config=None, proxy_headers=settings.profile == "k8s",
            forwarded_allow_ips="*" if settings.profile == "k8s" else None,
        )


def cmd_token(args: argparse.Namespace) -> None:
    entry = {"name": args.name, "token": secrets.token_urlsafe(32),
             "scopes": [s.strip() for s in args.scopes.split(",") if s.strip()]}
    print(yaml.safe_dump([entry], sort_keys=False), end="")


def cmd_toolkits(_: argparse.Namespace) -> None:
    from mcptemplate.toolkit import available_toolkits, resolve_toolkit

    for name in available_toolkits():
        print(f"{name:12} {resolve_toolkit(name).description}")


def cmd_discover(args: argparse.Namespace) -> None:
    from mcptemplate.discovery import browse

    found = browse(args.timeout)
    if not found:
        print("No MCP servers found.", file=sys.stderr)
    for s in found:
        print(f"{s['name']:24} {s['url']:40} auth={s.get('auth', '?')} profile={s.get('profile', '?')}")


def cmd_config(args: argparse.Namespace) -> None:
    s = load_settings(args.config, args.profile)
    print(yaml.safe_dump(s.model_dump(mode="json"), sort_keys=False), end="")  # SecretStr stays masked


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="mcptemplate")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the server")
    s.add_argument("--profile", choices=["local", "k8s"])
    s.add_argument("--config")
    s.add_argument("--port", type=int)
    s.add_argument("--stdio", action="store_true", help="use stdio transport instead of HTTP")
    s.set_defaults(fn=cmd_serve)

    t = sub.add_parser("token", help="generate a bearer token entry")
    t.add_argument("--name", default="agent")
    t.add_argument("--scopes", default="read,write")
    t.set_defaults(fn=cmd_token)

    sub.add_parser("toolkits", help="list installed toolkits").set_defaults(fn=cmd_toolkits)

    d = sub.add_parser("discover", help="find MCP servers on the LAN via mDNS")
    d.add_argument("--timeout", type=float, default=3.0)
    d.set_defaults(fn=cmd_discover)

    c = sub.add_parser("config", help="print effective configuration")
    c.add_argument("--profile", choices=["local", "k8s"])
    c.add_argument("--config")
    c.set_defaults(fn=cmd_config)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
