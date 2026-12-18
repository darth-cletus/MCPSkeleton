"""mcptemplate: a reusable MCP server framework for local-network and Kubernetes agents."""

__version__ = "0.1.0"  # defined first: submodules import it

from mcptemplate.auth import Principal, current_principal, requires_scope
from mcptemplate.config import Settings, load_settings
from mcptemplate.toolkit import Toolkit, ToolkitContext

__all__ = [
    "Principal",
    "Settings",
    "Toolkit",
    "ToolkitContext",
    "current_principal",
    "load_settings",
    "requires_scope",
]
