"""CLI entrypoint for running UDIP as a standalone MCP server (stdio or Streamable HTTP)."""

from __future__ import annotations

import argparse
import os

from .server import APIMCPBackend, build_mcp_server, is_mcp_sdk_available, log_stderr


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the UDIP MCP Server.")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default=os.environ.get("UDB_MCP_TRANSPORT", "stdio"),
        help="MCP transport layer (default: stdio)",
    )
    parser.add_argument(
        "--api-url",
        default=os.environ.get("UDB_API_URL", "http://127.0.0.1:8000"),
        help="Running UDIP FastAPI URL (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--workspace-id",
        default=os.environ.get("UDB_WORKSPACE_ID"),
        help="Workspace ID header to scope MCP calls",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("UDB_API_TOKEN"),
        help="Optional Bearer token for authenticated UDIP API",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for HTTP/SSE transports (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8090,
        help="Bind port for standalone HTTP/SSE transports (default: 8090)",
    )
    args = parser.parse_args(argv)

    if not is_mcp_sdk_available():
        log_stderr("ERROR: Optional `mcp` package not installed. Run: uv sync --extra mcp")
        raise SystemExit(1)

    backend = APIMCPBackend(
        base_url=args.api_url,
        token=args.token,
        workspace_id=args.workspace_id,
    )
    if args.transport == "stdio":
        log_stderr(f"Starting stdio MCP server targeting {args.api_url}")
        mcp = build_mcp_server(
            backend,
            transport_label="stdio",
            stateless_http=False,
            streamable_http_path="/mcp",
        )
        mcp.run(transport="stdio")
    else:
        import uvicorn

        log_stderr(
            f"Starting {args.transport} MCP server at http://{args.host}:{args.port}/mcp "
            f"(API: {args.api_url})"
        )
        mcp = build_mcp_server(
            backend,
            transport_label=args.transport,
            stateless_http=True,
            streamable_http_path="/mcp",
        )
        app = mcp.streamable_http_app() if args.transport == "streamable-http" else mcp.sse_app()
        uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
