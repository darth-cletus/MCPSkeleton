"""Configuration: one Settings model, two profiles, three sources.

Precedence (highest wins):  environment variables  >  YAML config file  >  profile defaults.

Environment variables use the prefix MCPTEMPLATE_ and "__" for nesting, e.g.
    MCPTEMPLATE_HTTP__PORT=9000
    MCPTEMPLATE_AUTH__TOKENS_FILE=/run/secrets/tokens.yaml
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Profile = Literal["local", "k8s"]
Transport = Literal["stdio", "http"]


class TokenSpec(BaseModel):
    """A static bearer token issued to one agent (or a group of agents)."""

    name: str  # who this token belongs to, e.g. "planner-agent"
    token: SecretStr
    scopes: list[str] = Field(default_factory=lambda: ["read"])


class AuthConfig(BaseModel):
    mode: Literal["none", "static"] = "static"
    tokens: list[TokenSpec] = Field(default_factory=list)
    # Path to a YAML file holding a list of TokenSpec. Preferred in k8s (mount a Secret).
    tokens_file: Path | None = None
    # Optional client IP allowlist, CIDR notation. Empty = allow all.
    allowed_networks: list[str] = Field(default_factory=list)


class HttpConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765
    path: str = "/mcp"
    # Stateless mode keeps no per-client session in memory, so any replica can serve any
    # request. Required for >1 replica behind a plain k8s Service.
    stateless: bool = False
    json_response: bool = False
    # Host-header allowlist (DNS-rebinding protection). Supports "host:*" port wildcards.
    # Empty list + non-loopback bind = protection disabled (we warn about this).
    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_origins: list[str] = Field(default_factory=list)


class DiscoveryConfig(BaseModel):
    """Advertise the server on the LAN via mDNS / Bonjour (_mcp._tcp.local.)."""

    enabled: bool = False
    service_name: str | None = None  # defaults to server name
    advertise_address: str | None = None  # defaults to auto-detected LAN IP


class PrometheusConfig(BaseModel):
    enabled: bool = True
    # None = serve /metrics on the main HTTP port. A number = separate listener, so an
    # Ingress for the MCP endpoint never exposes metrics (the k8s profile uses 9464).
    port: int | None = None
    host: str = "0.0.0.0"


class OtlpConfig(BaseModel):
    """Push to an OpenTelemetry Collector (or Jaeger/Tempo/etc.) over OTLP/HTTP.

    Leave `endpoint` unset to use the standard OTEL_EXPORTER_OTLP_* environment variables;
    if neither is set, nothing is pushed."""

    endpoint: str | None = None  # base URL, e.g. http://otel-collector:4318
    headers: dict[str, str] = Field(default_factory=dict)
    traces: bool = True
    metrics: bool = False  # Prometheus usually covers metrics; enable to push them too
    export_interval_seconds: float = 30


class ObservabilityConfig(BaseModel):
    enabled: bool = True
    service_name: str | None = None  # defaults to Settings.name
    traces_sample_ratio: float = Field(1.0, ge=0, le=1)
    # Label MCP metrics with the calling agent's name. Fine for a handful of agents;
    # turn off if you have many (each name is a new Prometheus series).
    include_principal: bool = True
    resource_attributes: dict[str, str] = Field(default_factory=dict)
    prometheus: PrometheusConfig = Field(default_factory=PrometheusConfig)
    otlp: OtlpConfig = Field(default_factory=OtlpConfig)


class ToolkitEntry(BaseModel):
    """Enable a toolkit and pass it options.

    `name` is either an entry-point name ("kv") or an import path ("my_pkg.tools:MyToolkit").
    """

    name: str
    enabled: bool = True
    options: dict[str, Any] = Field(default_factory=dict)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MCPTEMPLATE_", env_nested_delimiter="__", extra="ignore"
    )

    profile: Profile = "local"
    name: str = "mcptemplate"
    instructions: str | None = None
    transport: Transport = "http"
    log_level: str = "INFO"
    log_format: Literal["text", "json"] = "text"
    data_dir: Path = Path("./data")

    http: HttpConfig = Field(default_factory=HttpConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    toolkits: list[ToolkitEntry] = Field(
        default_factory=lambda: [ToolkitEntry(name="system"), ToolkitEntry(name="kv")]
    )


# Profile defaults. These are the *only* differences between "local" and "k8s";
# everything else is shared code.
PROFILE_DEFAULTS: dict[str, dict[str, Any]] = {
    "local": {
        "log_format": "text",
        "data_dir": "./data",
        "http": {"host": "0.0.0.0", "stateless": False},
        "discovery": {"enabled": True},
    },
    "k8s": {
        "log_format": "json",
        "data_dir": "/data",
        "http": {"host": "0.0.0.0", "stateless": True},
        "discovery": {"enabled": False},  # use a Service / DNS instead
        "auth": {"tokens_file": "/etc/mcptemplate/tokens.yaml"},
        "observability": {"prometheus": {"port": 9464}},  # keep metrics off the Ingress
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _env_overrides() -> dict[str, Any]:
    """Only the fields actually set in the environment, so they can sit on top of YAML.

    mode="python" keeps SecretStr objects intact; mode="json" would mask them to
    "**********" and silently break env-supplied tokens."""
    return Settings().model_dump(exclude_unset=True, mode="python")


def load_settings(config_file: str | Path | None = None, profile: str | None = None) -> Settings:
    file_data: dict[str, Any] = {}
    config_file = config_file or os.environ.get("MCPTEMPLATE_CONFIG")
    if config_file:
        file_data = yaml.safe_load(Path(config_file).read_text()) or {}

    env_data = _env_overrides()
    chosen = profile or env_data.get("profile") or file_data.get("profile") or "local"
    if chosen not in PROFILE_DEFAULTS:
        raise ValueError(f"Unknown profile {chosen!r}; expected one of {list(PROFILE_DEFAULTS)}")

    merged = _deep_merge(PROFILE_DEFAULTS[chosen], file_data)
    merged = _deep_merge(merged, env_data)
    merged["profile"] = chosen

    settings = Settings.model_validate(merged)
    if settings.auth.tokens_file and settings.auth.tokens_file.exists():
        raw = yaml.safe_load(settings.auth.tokens_file.read_text()) or []
        raw = raw.get("tokens", []) if isinstance(raw, dict) else raw
        settings.auth.tokens.extend(TokenSpec.model_validate(t) for t in raw)
    return settings
