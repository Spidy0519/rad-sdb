"""Model Context Protocol (MCP) server exposing UDIP read-only database intelligence tools."""

from .server import (
    APIMCPBackend,
    MCPBackend,
    MCPCallRecord,
    MCPCatalogError,
    build_mcp_server,
    get_mcp_catalog,
    get_mcp_tool_specs,
    is_mcp_sdk_available,
)

__all__ = [
    "APIMCPBackend",
    "MCPBackend",
    "MCPCallRecord",
    "MCPCatalogError",
    "build_mcp_server",
    "get_mcp_catalog",
    "get_mcp_tool_specs",
    "is_mcp_sdk_available",
]
