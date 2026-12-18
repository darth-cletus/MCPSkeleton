from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # so "examples.homelab_toolkit" imports in tests

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from mcptemplate import telemetry  # noqa: E402
from mcptemplate.app import build_http_app, build_server  # noqa: E402
from mcptemplate.config import AuthConfig, Settings, TokenSpec, ToolkitEntry  # noqa: E402

READER = "reader-token-0123456789"
WRITER = "writer-token-0123456789"
ADMIN = "admin-token-0123456789"


# Telemetry providers are process-global: install them once, with spans captured in memory.
SPANS = InMemorySpanExporter()
telemetry.setup(Settings(), span_exporter=SPANS)


@pytest.fixture
def spans() -> InMemorySpanExporter:
    SPANS.clear()
    return SPANS


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        auth=AuthConfig(mode="static", tokens=[
            TokenSpec(name="reader", token=READER, scopes=["read"]),
            TokenSpec(name="writer", token=WRITER, scopes=["read", "write"]),
            TokenSpec(name="ops", token=ADMIN, scopes=["admin"]),
        ]),
        toolkits=[ToolkitEntry(name="system"), ToolkitEntry(name="kv")],
    )


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live_server(settings: Settings):
    """Run the real ASGI stack under uvicorn in a background thread."""
    settings.http.host = "127.0.0.1"
    settings.http.port = _free_port()
    app = build_http_app(build_server(settings))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=settings.http.port,
                                           log_level="warning", log_config=None))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{settings.http.port}"
    server.should_exit = True
    t.join(timeout=5)
