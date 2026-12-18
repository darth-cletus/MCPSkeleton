"""LAN discovery: advertise this server over mDNS/Bonjour as _mcp._tcp.local.

Agents (or `mcptemplate discover`) can then find servers without hard-coded IPs.
Optional: requires `pip install mcptemplate[lan]`. Disabled in the k8s profile, where a
Service name is the discovery mechanism.
"""

from __future__ import annotations

import logging
import socket
from contextlib import contextmanager
from collections.abc import Iterator

from mcptemplate.config import Settings

log = logging.getLogger(__name__)
SERVICE_TYPE = "_mcp._tcp.local."


def _lan_ip() -> str:
    # No packets are sent; this just asks the OS which interface routes outward.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


@contextmanager
def advertise(settings: Settings) -> Iterator[None]:
    if not settings.discovery.enabled or settings.transport != "http":
        yield
        return
    try:
        from zeroconf import ServiceInfo, Zeroconf
    except ImportError:
        log.warning("discovery.enabled but zeroconf is not installed (pip install 'mcptemplate[lan]')")
        yield
        return

    address = settings.discovery.advertise_address or _lan_ip()
    instance = settings.discovery.service_name or settings.name
    info = ServiceInfo(
        SERVICE_TYPE,
        f"{instance}.{SERVICE_TYPE}",
        addresses=[socket.inet_aton(address)],
        port=settings.http.port,
        properties={
            "path": settings.http.path,
            "auth": settings.auth.mode,
            "profile": settings.profile,
        },
        server=f"{socket.gethostname()}.local.",
    )
    zc = Zeroconf()
    try:
        zc.register_service(info)
        log.info("Advertising %s at http://%s:%d%s", instance, address, settings.http.port, settings.http.path)
        yield
    finally:
        zc.unregister_service(info)
        zc.close()


def browse(timeout: float = 3.0) -> list[dict[str, str]]:
    """Find mcptemplate (and other _mcp._tcp) servers on the LAN."""
    import time

    from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

    found: list[dict[str, str]] = []
    zc = Zeroconf()

    class Listener(ServiceListener):
        def add_service(self, zc: Zeroconf, type_: str, name: str) -> None:
            info = zc.get_service_info(type_, name)
            if not info:
                return
            props = {k.decode(): (v or b"").decode() for k, v in info.properties.items()}
            for addr in info.parsed_addresses():
                found.append({"name": name.removesuffix("." + type_),
                              "url": f"http://{addr}:{info.port}{props.get('path', '/mcp')}", **props})

        def update_service(self, *a: object) -> None: ...
        def remove_service(self, *a: object) -> None: ...

    ServiceBrowser(zc, SERVICE_TYPE, Listener())
    time.sleep(timeout)
    zc.close()
    return found
