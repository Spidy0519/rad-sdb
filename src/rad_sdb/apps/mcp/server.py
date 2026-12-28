"""UDIP Model Context Protocol (MCP) server supporting stdio and Streamable HTTP transports.

Exposes 11 read-only, snapshot-pinned, AST-guarded database intelligence tools,
3 resources, and 2 guided prompts so external AI clients (Claude Desktop, Cursor,
VS Code, Antigravity, custom Python/TS MCP agents) can connect safely.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from rad_sdb.sdk.client import UDBClient

try:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    _MCP_AVAILABLE = True
except ImportError:  # pragma: no cover - optional extra
    FastMCP = None  # type: ignore[assignment,misc]
    ToolAnnotations = None  # type: ignore[assignment,misc]
    _MCP_AVAILABLE = False

MCP_SERVER_NAME = "udip-database-intelligence"
MCP_SERVER_VERSION = "0.1.2"
MCP_INSTRUCTIONS = (
    "UDIP provides deterministic, read-only database metadata and AST-validated SQL execution. "
    "Always start with `list_databases`, then inspect schema via `list_tables`, `describe_table`, "
    "`get_relationships`, or `get_trusted_context` before calling `execute_readonly_sql`. "
    "Raw source rows are never cached in metadata, and internal `_udb_*` / `udb_meta` tables are blocked."
)


def is_mcp_sdk_available() -> bool:
    """Return True when the optional ``mcp`` Python SDK is installed."""
    return _MCP_AVAILABLE


def get_mcp_sdk_version() -> str | None:
    if not _MCP_AVAILABLE:
        return None
    try:
        from importlib.metadata import version

        return version("mcp")
    except Exception:
        return "installed"


class MCPCatalogError(RuntimeError):
    """Raised when an MCP tool call references an unknown tool or invalid arguments."""


@dataclass
class MCPCallRecord:
    """In-memory audit entry for recent MCP tool invocations (zero secrets stored)."""

    timestamp: str
    tool_name: str
    transport: str
    ok: bool
    duration_ms: float
    args_summary: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "tool_name": self.tool_name,
            "transport": self.transport,
            "ok": self.ok,
            "duration_ms": round(self.duration_ms, 2),
            "args_summary": self.args_summary,
            "error": self.error,
        }


@dataclass
class MCPCallLog:
    """Thread-safe ring buffer of the latest 50 MCP tool calls."""

    maxlen: int = 50
    _items: deque[MCPCallRecord] = field(init=False)
    _lock: threading.Lock = field(init=False)

    def __post_init__(self) -> None:
        self._items = deque(maxlen=self.maxlen)
        self._lock = threading.Lock()

    def record(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        transport: str,
        ok: bool,
        duration_ms: float,
        error: str | None = None,
    ) -> None:
        # Keep only compact non-secret argument preview
        safe_items: list[str] = []
        for k, v in args.items():
            if v in ("", None):
                continue
            val = str(v)
            if len(val) > 60:
                val = val[:57] + "..."
            safe_items.append(f"{k}={val}")
        summary = ", ".join(safe_items) if safe_items else "(no args)"
        rec = MCPCallRecord(
            timestamp=datetime.now(UTC).isoformat(),
            tool_name=tool_name,
            transport=transport,
            ok=ok,
            duration_ms=duration_ms,
            args_summary=summary,
            error=(error[:240] if error else None),
        )
        with self._lock:
            self._items.appendleft(rec)

    def list_recent(self) -> list[dict[str, Any]]:
        with self._lock:
            return [item.to_dict() for item in self._items]


class MCPBackend(Protocol):
    """Protocol decoupling MCP tool handlers from HTTP vs direct in-process execution."""

    def list_databases(self) -> list[dict[str, Any]]: ...
    def get_database_overview(self) -> dict[str, Any]: ...
    def list_tables(
        self,
        source_id: str,
        *,
        search: str = "",
        schema_name: str = "",
        limit: int = 50,
        snapshot_id: str = "",
    ) -> dict[str, Any]: ...
    def describe_table(
        self,
        source_id: str,
        table_name: str,
        *,
        snapshot_id: str = "",
    ) -> dict[str, Any]: ...
    def search_metadata(
        self,
        source_id: str,
        query: str,
        *,
        limit: int = 25,
        snapshot_id: str = "",
    ) -> list[dict[str, Any]]: ...
    def get_relationships(
        self,
        source_id: str,
        *,
        snapshot_id: str = "",
    ) -> dict[str, Any]: ...
    def get_schema_diff(
        self,
        source_id: str,
        *,
        base_snapshot_id: str = "",
        target_snapshot_id: str = "",
    ) -> dict[str, Any]: ...
    def get_trusted_context(
        self,
        source_id: str,
        *,
        question: str = "",
        max_tables: int = 8,
        snapshot_id: str = "",
    ) -> dict[str, Any]: ...
    def list_semantic_mappings(
        self,
        *,
        source_id: str = "",
        status: str = "",
        snapshot_id: str = "",
    ) -> list[dict[str, Any]]: ...
    def execute_readonly_sql(
        self,
        source_id: str,
        sql: str,
        *,
        max_rows: int = 50,
        snapshot_id: str = "",
    ) -> dict[str, Any]: ...
    def ask_database(
        self,
        source_id: str,
        question: str,
        *,
        session_id: str = "mcp",
        max_rows: int = 50,
        ai_summarize: bool = False,
        snapshot_id: str = "",
    ) -> dict[str, Any]: ...


class APIMCPBackend:
    """MCP backend calling a running UDIP FastAPI server via ``UDBClient`` (used by stdio CLI)."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        *,
        token: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        self._base_url = base_url
        self._token = token
        self._workspace_id = workspace_id

    def _client(self) -> UDBClient:
        return UDBClient(
            base_url=self._base_url,
            token=self._token,
            workspace_id=self._workspace_id,
            timeout=60.0,
        )

    def _resolve_snapshot_id(self, client: UDBClient, source_id: str, snapshot_id: str) -> str:
        if snapshot_id:
            return snapshot_id
        src = client.get_source(source_id)
        active = src.get("active_snapshot_id")
        if not active:
            raise MCPCatalogError(
                f"Database '{src.get('name', source_id)}' has no active snapshot yet. Run a scan first."
            )
        return str(active)

    def list_databases(self) -> list[dict[str, Any]]:
        with self._client() as c:
            return c.list_sources()

    def get_database_overview(self) -> dict[str, Any]:
        with self._client() as c:
            return c.get_overview()

    def list_tables(
        self,
        source_id: str,
        *,
        search: str = "",
        schema_name: str = "",
        limit: int = 50,
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        with self._client() as c:
            sid = self._resolve_snapshot_id(c, source_id, snapshot_id)
            return c.list_objects(
                sid,
                search=search or None,
                schema_name=schema_name or None,
                limit=max(1, min(limit, 200)),
            )

    def describe_table(
        self,
        source_id: str,
        table_name: str,
        *,
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        with self._client() as c:
            sid = self._resolve_snapshot_id(c, source_id, snapshot_id)
            res = c.list_objects(sid, search=table_name, limit=50)
            target = table_name.lower()
            exact = next(
                (
                    obj
                    for obj in res.get("items", [])
                    if obj.get("name", "").lower() == target
                    or f"{obj.get('schema_name', '')}.{obj.get('name', '')}".lower() == target
                ),
                None,
            )
            if exact is None:
                raise MCPCatalogError(f"Table '{table_name}' not found in snapshot '{sid}'.")
            return exact

    def search_metadata(
        self,
        source_id: str,
        query: str,
        *,
        limit: int = 25,
        snapshot_id: str = "",
    ) -> list[dict[str, Any]]:
        with self._client() as c:
            sid = self._resolve_snapshot_id(c, source_id, snapshot_id)
            return c.search(sid, query, limit=max(1, min(limit, 100)))

    def get_relationships(self, source_id: str, *, snapshot_id: str = "") -> dict[str, Any]:
        with self._client() as c:
            sid = self._resolve_snapshot_id(c, source_id, snapshot_id)
            return c.get_graph(sid)

    def get_schema_diff(
        self,
        source_id: str,
        *,
        base_snapshot_id: str = "",
        target_snapshot_id: str = "",
    ) -> dict[str, Any]:
        with self._client() as c:
            snaps = c.list_snapshots(source_id)
            if not base_snapshot_id or not target_snapshot_id:
                if len(snaps) < 2:
                    raise MCPCatalogError(
                        "At least two snapshots are required to compute a schema diff."
                    )
                target_snapshot_id = target_snapshot_id or str(snaps[0]["id"])
                base_snapshot_id = base_snapshot_id or str(snaps[1]["id"])
            return c.get_diff(base_snapshot_id, target_snapshot_id)

    def get_trusted_context(
        self,
        source_id: str,
        *,
        question: str = "",
        max_tables: int = 8,
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        with self._client() as c:
            sid = self._resolve_snapshot_id(c, source_id, snapshot_id)
            ctx = c.get_context(sid)
            if question:
                q_terms = {t.strip().lower() for t in question.split() if len(t.strip()) >= 2}
                tables = ctx.get("tables", [])
                scored = sorted(
                    tables,
                    key=lambda t: sum(
                        1
                        for term in q_terms
                        if term in str(t.get("table", "")).lower()
                        or any(term in str(col.get("name", "")).lower() for col in t.get("columns", []))
                    ),
                    reverse=True,
                )
                ctx["tables"] = scored[: max(1, min(max_tables, 30))]
            return ctx

    def list_semantic_mappings(
        self,
        *,
        source_id: str = "",
        status: str = "",
        snapshot_id: str = "",
    ) -> list[dict[str, Any]]:
        with self._client() as c:
            return c.list_review_queue(
                source_id=source_id or None,
                snapshot_id=snapshot_id or None,
                status=status or None,
            )

    def execute_readonly_sql(
        self,
        source_id: str,
        sql: str,
        *,
        max_rows: int = 50,
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        with self._client() as c:
            return c.execute_readonly_sql(
                source_id,
                sql,
                max_rows=max(1, min(max_rows, 200)),
                snapshot_id=snapshot_id or None,
            )

    def ask_database(
        self,
        source_id: str,
        question: str,
        *,
        session_id: str = "mcp",
        max_rows: int = 50,
        ai_summarize: bool = False,
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        with self._client() as c:
            return c.ask_source(
                source_id,
                question,
                session_id=session_id,
                max_rows=max(1, min(max_rows, 200)),
                ai_summarize=ai_summarize,
                snapshot_id=snapshot_id or None,
            )


def get_mcp_tool_specs() -> list[dict[str, Any]]:
    """Canonical metadata & JSON schemas for all exposed UDIP MCP tools."""
    return [
        {
            "name": "list_databases",
            "title": "List Databases",
            "category": "Discovery",
            "description": "List all connected databases in the workspace with provider, active snapshot, read-only status, drift status, and metadata location.",
            "read_only": True,
            "ast_guarded": False,
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "example_args": {},
        },
        {
            "name": "get_database_overview",
            "title": "Database Overview",
            "category": "Discovery",
            "description": "Return workspace-wide catalog metrics: sources, snapshots, tables, columns, Reference Models, scan health, and mapping review counts.",
            "read_only": True,
            "ast_guarded": False,
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "example_args": {},
        },
        {
            "name": "list_tables",
            "title": "List Tables",
            "category": "Schema",
            "description": "List discovered business tables and views in a database's active (or specified) immutable snapshot. Excludes internal `_udb_*` tables.",
            "read_only": True,
            "ast_guarded": False,
            "input_schema": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string", "description": "Database source ID from list_databases."},
                    "search": {"type": "string", "description": "Optional substring filter.", "default": ""},
                    "schema_name": {"type": "string", "description": "Optional schema filter.", "default": ""},
                    "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
                    "snapshot_id": {"type": "string", "default": ""},
                },
                "required": ["source_id"],
            },
            "example_args": {"source_id": "<SOURCE_ID>", "limit": 20},
        },
        {
            "name": "describe_table",
            "title": "Describe Table",
            "category": "Schema",
            "description": "Inspect one table's full structural definition: columns, data types, nullability, primary/foreign keys, defaults, comments, constraints, and indexes.",
            "read_only": True,
            "ast_guarded": False,
            "input_schema": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string"},
                    "table_name": {"type": "string", "description": "Table name or schema.table."},
                    "snapshot_id": {"type": "string", "default": ""},
                },
                "required": ["source_id", "table_name"],
            },
            "example_args": {"source_id": "<SOURCE_ID>", "table_name": "users"},
        },
        {
            "name": "search_metadata",
            "title": "Search Metadata",
            "category": "Intelligence",
            "description": "Search tables, columns, and approved semantic concepts inside the pinned metadata snapshot without scanning raw business rows.",
            "read_only": True,
            "ast_guarded": False,
            "input_schema": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string"},
                    "query": {"type": "string", "description": "Keyword, table name, column name, or business concept."},
                    "limit": {"type": "integer", "default": 25, "minimum": 1, "maximum": 100},
                    "snapshot_id": {"type": "string", "default": ""},
                },
                "required": ["source_id", "query"],
            },
            "example_args": {"source_id": "<SOURCE_ID>", "query": "id", "limit": 10},
        },
        {
            "name": "get_relationships",
            "title": "Get Relationships",
            "category": "Intelligence",
            "description": "Return the declared foreign-key join graph (nodes and edges) for a snapshot so agents can build accurate multi-table joins.",
            "read_only": True,
            "ast_guarded": False,
            "input_schema": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string"},
                    "snapshot_id": {"type": "string", "default": ""},
                },
                "required": ["source_id"],
            },
            "example_args": {"source_id": "<SOURCE_ID>"},
        },
        {
            "name": "get_schema_diff",
            "title": "Get Schema Diff",
            "category": "Schema",
            "description": "Compare two immutable snapshots to inspect added, removed, and modified objects/columns plus uncertain possible-rename candidates.",
            "read_only": True,
            "ast_guarded": False,
            "input_schema": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string"},
                    "base_snapshot_id": {"type": "string", "default": ""},
                    "target_snapshot_id": {"type": "string", "default": ""},
                },
                "required": ["source_id"],
            },
            "example_args": {"source_id": "<SOURCE_ID>"},
        },
        {
            "name": "get_trusted_context",
            "title": "Get Trusted Context",
            "category": "Intelligence",
            "description": "Build a minimal-token metadata context packet (relevant tables, declared FK joins, approved semantic concepts, ambiguous terms). Zero raw rows exposed.",
            "read_only": True,
            "ast_guarded": False,
            "input_schema": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string"},
                    "question": {"type": "string", "default": ""},
                    "max_tables": {"type": "integer", "default": 8, "minimum": 1, "maximum": 30},
                    "snapshot_id": {"type": "string", "default": ""},
                },
                "required": ["source_id"],
            },
            "example_args": {"source_id": "<SOURCE_ID>", "question": "show record counts", "max_tables": 8},
        },
        {
            "name": "list_semantic_mappings",
            "title": "List Semantic Mappings",
            "category": "Semantics",
            "description": "List Reference Model column-to-concept mappings along with separate immutable evidence records and human review status.",
            "read_only": True,
            "ast_guarded": False,
            "input_schema": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string", "default": ""},
                    "status": {"type": "string", "description": "approved | needs_review | rejected | stale", "default": ""},
                    "snapshot_id": {"type": "string", "default": ""},
                },
                "required": [],
            },
            "example_args": {"status": "approved"},
        },
        {
            "name": "execute_readonly_sql",
            "title": "Execute Read-Only SQL",
            "category": "Safe SQL & AI",
            "description": "Validate a single SELECT query via SQLGlot AST guard (blocks DDL/DML, `_udb_*`/`udb_meta`, dangerous functions, hallucinated tables/columns, caps LIMIT) and execute strictly read-only.",
            "read_only": True,
            "ast_guarded": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string"},
                    "sql": {"type": "string", "description": "Single read-only SELECT statement."},
                    "max_rows": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
                    "snapshot_id": {"type": "string", "default": ""},
                },
                "required": ["source_id", "sql"],
            },
            "example_args": {"source_id": "<SOURCE_ID>", "sql": "SELECT 1 AS ok", "max_rows": 20},
        },
        {
            "name": "ask_database",
            "title": "Ask Database (AI Pipeline)",
            "category": "Safe SQL & AI",
            "description": "Run UDIP's 4-stage natural-language pipeline (intent routing -> normalized SQL -> AST validation + read-only execution -> structured summary) with isolated per-DB memory.",
            "read_only": True,
            "ast_guarded": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "source_id": {"type": "string"},
                    "question": {"type": "string"},
                    "session_id": {"type": "string", "default": "mcp"},
                    "max_rows": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
                    "ai_summarize": {"type": "boolean", "default": False},
                    "snapshot_id": {"type": "string", "default": ""},
                },
                "required": ["source_id", "question"],
            },
            "example_args": {"source_id": "<SOURCE_ID>", "question": "List all tables in the database"},
        },
    ]


def get_mcp_resources_spec() -> list[dict[str, str]]:
    return [
        {
            "uri": "udip://databases",
            "name": "Connected Databases",
            "description": "JSON list of all registered databases and active snapshots.",
            "mime_type": "application/json",
        },
        {
            "uri": "udip://overview",
            "name": "Workspace Overview",
            "description": "Aggregated metadata catalog, scan health, and semantic review metrics.",
            "mime_type": "application/json",
        },
        {
            "uri": "udip://databases/{source_id}/context",
            "name": "Trusted Metadata Context",
            "description": "Active snapshot metadata context packet with joins and ambiguous terms.",
            "mime_type": "application/json",
        },
    ]


def get_mcp_prompts_spec() -> list[dict[str, Any]]:
    return [
        {
            "name": "analyze_database",
            "description": "Guide an MCP client through safe, read-only schema discovery and relationship analysis.",
            "arguments": [{"name": "source_id", "required": True}],
        },
        {
            "name": "safe_sql_query",
            "description": "Instruct an MCP client to inspect trusted metadata context before calling execute_readonly_sql.",
            "arguments": [
                {"name": "source_id", "required": True},
                {"name": "question", "required": True},
            ],
        },
    ]


def dispatch_mcp_tool(
    backend: MCPBackend,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    call_log: MCPCallLog | None = None,
    transport: str = "playground",
) -> Any:
    """Invoke a named MCP tool through ``backend`` and record audit metadata."""
    args = dict(arguments or {})
    t0 = time.perf_counter()
    try:
        if tool_name == "list_databases":
            result: Any = backend.list_databases()
        elif tool_name == "get_database_overview":
            result = backend.get_database_overview()
        elif tool_name == "list_tables":
            result = backend.list_tables(
                str(args["source_id"]),
                search=str(args.get("search", "") or ""),
                schema_name=str(args.get("schema_name", "") or ""),
                limit=int(args.get("limit", 50)),
                snapshot_id=str(args.get("snapshot_id", "") or ""),
            )
        elif tool_name == "describe_table":
            result = backend.describe_table(
                str(args["source_id"]),
                str(args["table_name"]),
                snapshot_id=str(args.get("snapshot_id", "") or ""),
            )
        elif tool_name == "search_metadata":
            result = backend.search_metadata(
                str(args["source_id"]),
                str(args["query"]),
                limit=int(args.get("limit", 25)),
                snapshot_id=str(args.get("snapshot_id", "") or ""),
            )
        elif tool_name == "get_relationships":
            result = backend.get_relationships(
                str(args["source_id"]),
                snapshot_id=str(args.get("snapshot_id", "") or ""),
            )
        elif tool_name == "get_schema_diff":
            result = backend.get_schema_diff(
                str(args["source_id"]),
                base_snapshot_id=str(args.get("base_snapshot_id", "") or ""),
                target_snapshot_id=str(args.get("target_snapshot_id", "") or ""),
            )
        elif tool_name == "get_trusted_context":
            result = backend.get_trusted_context(
                str(args["source_id"]),
                question=str(args.get("question", "") or ""),
                max_tables=int(args.get("max_tables", 8)),
                snapshot_id=str(args.get("snapshot_id", "") or ""),
            )
        elif tool_name == "list_semantic_mappings":
            result = backend.list_semantic_mappings(
                source_id=str(args.get("source_id", "") or ""),
                status=str(args.get("status", "") or ""),
                snapshot_id=str(args.get("snapshot_id", "") or ""),
            )
        elif tool_name == "execute_readonly_sql":
            result = backend.execute_readonly_sql(
                str(args["source_id"]),
                str(args["sql"]),
                max_rows=int(args.get("max_rows", 50)),
                snapshot_id=str(args.get("snapshot_id", "") or ""),
            )
        elif tool_name == "ask_database":
            result = backend.ask_database(
                str(args["source_id"]),
                str(args["question"]),
                session_id=str(args.get("session_id", "mcp") or "mcp"),
                max_rows=int(args.get("max_rows", 50)),
                ai_summarize=bool(args.get("ai_summarize", False)),
                snapshot_id=str(args.get("snapshot_id", "") or ""),
            )
        else:
            raise MCPCatalogError(f"Unknown MCP tool: '{tool_name}'.")
        if call_log is not None:
            call_log.record(
                tool_name,
                args,
                transport=transport,
                ok=True,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
            )
        return result
    except Exception as exc:
        if call_log is not None:
            call_log.record(
                tool_name,
                args,
                transport=transport,
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error=str(exc),
            )
        raise


def build_mcp_server(
    backend: MCPBackend,
    *,
    call_log: MCPCallLog | None = None,
    transport_label: str = "streamable-http",
    stateless_http: bool = True,
    streamable_http_path: str = "/",
    json_response: bool = True,
) -> Any:
    """Create a configured ``FastMCP`` instance exposing all UDIP tools, resources, and prompts."""
    if not _MCP_AVAILABLE:
        raise RuntimeError(
            "The optional `mcp` package is not installed. Install with: uv sync --extra mcp"
        )

    mcp = FastMCP(
        MCP_SERVER_NAME,
        instructions=MCP_INSTRUCTIONS,
        stateless_http=stateless_http,
        streamable_http_path=streamable_http_path,
        json_response=json_response,
    )
    ro_annotations = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
    query_annotations = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )

    def _call(name: str, args: dict[str, Any]) -> Any:
        return dispatch_mcp_tool(
            backend, name, args, call_log=call_log, transport=transport_label
        )

    @mcp.tool(annotations=ro_annotations)
    def list_databases() -> list[dict[str, Any]]:
        """List all connected databases with active snapshot, drift status, and metadata location."""
        return _call("list_databases", {})

    @mcp.tool(annotations=ro_annotations)
    def get_database_overview() -> dict[str, Any]:
        """Return workspace-wide catalog counts, scan health, and semantic review metrics."""
        return _call("get_database_overview", {})

    @mcp.tool(annotations=ro_annotations)
    def list_tables(
        source_id: str,
        search: str = "",
        schema_name: str = "",
        limit: int = 50,
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        """List discovered business tables and views in a snapshot (excludes internal `_udb_*`)."""
        return _call(
            "list_tables",
            {
                "source_id": source_id,
                "search": search,
                "schema_name": schema_name,
                "limit": limit,
                "snapshot_id": snapshot_id,
            },
        )

    @mcp.tool(annotations=ro_annotations)
    def describe_table(
        source_id: str,
        table_name: str,
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        """Describe columns, types, PK/FK flags, constraints, and indexes for one table."""
        return _call(
            "describe_table",
            {"source_id": source_id, "table_name": table_name, "snapshot_id": snapshot_id},
        )

    @mcp.tool(annotations=ro_annotations)
    def search_metadata(
        source_id: str,
        query: str,
        limit: int = 25,
        snapshot_id: str = "",
    ) -> list[dict[str, Any]]:
        """Search tables, columns, and approved semantic concepts inside the pinned snapshot."""
        return _call(
            "search_metadata",
            {
                "source_id": source_id,
                "query": query,
                "limit": limit,
                "snapshot_id": snapshot_id,
            },
        )

    @mcp.tool(annotations=ro_annotations)
    def get_relationships(source_id: str, snapshot_id: str = "") -> dict[str, Any]:
        """Return the declared foreign-key join graph (nodes and edges) for a snapshot."""
        return _call("get_relationships", {"source_id": source_id, "snapshot_id": snapshot_id})

    @mcp.tool(annotations=ro_annotations)
    def get_schema_diff(
        source_id: str,
        base_snapshot_id: str = "",
        target_snapshot_id: str = "",
    ) -> dict[str, Any]:
        """Compare two snapshots for added/removed/changed columns and uncertain rename candidates."""
        return _call(
            "get_schema_diff",
            {
                "source_id": source_id,
                "base_snapshot_id": base_snapshot_id,
                "target_snapshot_id": target_snapshot_id,
            },
        )

    @mcp.tool(annotations=ro_annotations)
    def get_trusted_context(
        source_id: str,
        question: str = "",
        max_tables: int = 8,
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        """Return a minimal-token metadata context packet (no raw rows) for accurate SQL generation."""
        return _call(
            "get_trusted_context",
            {
                "source_id": source_id,
                "question": question,
                "max_tables": max_tables,
                "snapshot_id": snapshot_id,
            },
        )

    @mcp.tool(annotations=ro_annotations)
    def list_semantic_mappings(
        source_id: str = "",
        status: str = "",
        snapshot_id: str = "",
    ) -> list[dict[str, Any]]:
        """List Reference Model semantic mappings with evidence records and review status."""
        return _call(
            "list_semantic_mappings",
            {"source_id": source_id, "status": status, "snapshot_id": snapshot_id},
        )

    @mcp.tool(annotations=query_annotations)
    def execute_readonly_sql(
        source_id: str,
        sql: str,
        max_rows: int = 50,
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        """Validate SQL with SQLGlot AST guard (blocks DDL/DML & `_udb_*`) and run read-only."""
        return _call(
            "execute_readonly_sql",
            {
                "source_id": source_id,
                "sql": sql,
                "max_rows": max_rows,
                "snapshot_id": snapshot_id,
            },
        )

    @mcp.tool(annotations=query_annotations)
    def ask_database(
        source_id: str,
        question: str,
        session_id: str = "mcp",
        max_rows: int = 50,
        ai_summarize: bool = False,
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        """Ask a natural-language question using UDIP's 4-stage read-only AI pipeline."""
        return _call(
            "ask_database",
            {
                "source_id": source_id,
                "question": question,
                "session_id": session_id,
                "max_rows": max_rows,
                "ai_summarize": ai_summarize,
                "snapshot_id": snapshot_id,
            },
        )

    @mcp.resource("udip://databases", mime_type="application/json")
    def resource_databases() -> str:
        return json.dumps(backend.list_databases(), indent=2, default=str)

    @mcp.resource("udip://overview", mime_type="application/json")
    def resource_overview() -> str:
        return json.dumps(backend.get_database_overview(), indent=2, default=str)

    @mcp.resource("udip://databases/{source_id}/context", mime_type="application/json")
    def resource_context(source_id: str) -> str:
        return json.dumps(backend.get_trusted_context(source_id), indent=2, default=str)

    @mcp.prompt()
    def analyze_database(source_id: str) -> str:
        """Guide safe read-only schema exploration for a connected database."""
        return (
            f"Analyze the database with source_id='{source_id}' using UDIP MCP tools. "
            "1) Call `list_tables` to discover entities. "
            "2) Call `get_relationships` to inspect foreign-key joins. "
            "3) Call `list_semantic_mappings` with status='approved' to learn business meanings. "
            "4) Summarize the domain model and key tables without running write SQL."
        )

    @mcp.prompt()
    def safe_sql_query(source_id: str, question: str) -> str:
        """Guide safe AST-validated SQL generation for a question."""
        return (
            f"Answer '{question}' against database source_id='{source_id}'. "
            "First call `get_trusted_context(source_id, question=...)` to fetch relevant tables, "
            "declared joins, and ambiguous terms. Then execute a single SELECT query via "
            "`execute_readonly_sql` with an explicit LIMIT."
        )

    return mcp


def get_mcp_catalog(
    *,
    api_base_url: str = "http://127.0.0.1:8000",
    workspace_id: str = "ws_default",
    project_root: str | None = None,
    recent_calls: list[dict[str, Any]] | None = None,
    http_mounted: bool = False,
) -> dict[str, Any]:
    """Build full MCP status, tool catalog, client config snippets, and recent audit calls."""
    root = project_root or str(Path.cwd())
    base = api_base_url.rstrip("/")
    http_url = f"{base}/mcp/"
    tools = get_mcp_tool_specs()
    resources = get_mcp_resources_spec()
    prompts = get_mcp_prompts_spec()
    stdio_command = f"uv --directory \"{root}\" run --no-sync python -m rad_sdb.apps.mcp --transport stdio --api-url {base}"

    configs = {
        "streamable_http": {
            "label": "Universal Streamable HTTP",
            "file_hint": "Any MCP client supporting HTTP (Antigravity, Cursor, Claude Code, custom)",
            "json": json.dumps(
                {
                    "mcpServers": {
                        "udip": {
                            "url": http_url,
                        }
                    }
                },
                indent=2,
            ),
        },
        "claude_desktop": {
            "label": "Claude Desktop (stdio)",
            "file_hint": "%APPDATA%\\Claude\\claude_desktop_config.json (Windows) · ~/Library/Application Support/Claude/claude_desktop_config.json (macOS)",
            "json": json.dumps(
                {
                    "mcpServers": {
                        "udip": {
                            "command": "uv",
                            "args": [
                                "--directory",
                                root,
                                "run",
                                "--no-sync",
                                "python",
                                "-m",
                                "rad_sdb.apps.mcp",
                                "--transport",
                                "stdio",
                            ],
                            "env": {
                                "UDB_API_URL": base,
                                "UDB_WORKSPACE_ID": workspace_id,
                            },
                        }
                    }
                },
                indent=2,
            ),
        },
        "cursor": {
            "label": "Cursor (.cursor/mcp.json)",
            "file_hint": "Project root: .cursor/mcp.json or global ~/.cursor/mcp.json",
            "json": json.dumps(
                {
                    "mcpServers": {
                        "udip": {
                            "url": http_url,
                        }
                    }
                },
                indent=2,
            ),
        },
        "vscode": {
            "label": "VS Code (.vscode/mcp.json)",
            "file_hint": "Workspace: .vscode/mcp.json (GitHub Copilot / MCP extensions)",
            "json": json.dumps(
                {
                    "servers": {
                        "udip": {
                            "type": "http",
                            "url": http_url,
                        }
                    }
                },
                indent=2,
            ),
        },
        "claude_code_cli": {
            "label": "Claude Code CLI",
            "file_hint": "Run in any project terminal",
            "json": f"claude mcp add --transport http udip {http_url}",
        },
        "python_sdk": {
            "label": "Python MCP Client",
            "file_hint": "Connect from any Python project using the official `mcp` SDK",
            "json": (
                "import asyncio\n"
                "from mcp import ClientSession\n"
                "from mcp.client.streamable_http import streamablehttp_client\n\n"
                "async def main():\n"
                f"    async with streamablehttp_client('{http_url}') as (read, write, _):\n"
                "        async with ClientSession(read, write) as session:\n"
                "            await session.initialize()\n"
                "            tools = await session.list_tools()\n"
                "            print([t.name for t in tools.tools])\n"
                "            dbs = await session.call_tool('list_databases', {})\n"
                "            print(dbs.content)\n\n"
                "asyncio.run(main())"
            ),
        },
    }

    return {
        "server_name": MCP_SERVER_NAME,
        "version": MCP_SERVER_VERSION,
        "instructions": MCP_INSTRUCTIONS,
        "sdk_available": _MCP_AVAILABLE,
        "sdk_version": get_mcp_sdk_version(),
        "http_mounted": http_mounted,
        "http_url": http_url,
        "stdio_command": stdio_command,
        "workspace_id": workspace_id,
        "tools_count": len(tools),
        "resources_count": len(resources),
        "prompts_count": len(prompts),
        "tools": tools,
        "resources": resources,
        "prompts": prompts,
        "client_configs": configs,
        "recent_calls": recent_calls or [],
    }


def log_stderr(message: str) -> None:
    """Safe diagnostic logging for stdio transport (never corrupts stdout JSON-RPC)."""
    print(f"[udip-mcp] {message}", file=sys.stderr, flush=True)
