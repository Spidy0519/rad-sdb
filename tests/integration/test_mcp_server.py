"""Integration tests for the UDIP MCP Server (Streamable HTTP, Playground API, and SQL guards)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from rad_sdb.apps.api.main import create_app
from rad_sdb.core.config import Settings


def _make_sample_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE departments (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE staff ("
            "id INTEGER PRIMARY KEY, "
            "full_name TEXT NOT NULL, "
            "dept_id INTEGER REFERENCES departments(id))"
        )
        conn.execute("INSERT INTO departments (id, name) VALUES (1, 'Engineering'), (2, 'Sales')")
        conn.execute(
            "INSERT INTO staff (id, full_name, dept_id) VALUES (10, 'Alice', 1), (11, 'Bob', 2)"
        )
        conn.commit()
    finally:
        conn.close()


def _test_settings(tmp_path: Path) -> Settings:
    return Settings(
        storage_mode="in_db",
        connections_registry_path=str(tmp_path / "connections.json"),
        ai_env_path=None,
        ai_config_path=None,
        default_workspace_id="ws_mcp",
    )


def test_mcp_info_playground_and_sql_guard(tmp_path: Path) -> None:
    db_path = tmp_path / "org.db"
    _make_sample_sqlite(db_path)
    app = create_app(_test_settings(tmp_path))

    with TestClient(app) as client:
        # 1. MCP catalog info
        info_resp = client.get("/api/v1/mcp/info")
        assert info_resp.status_code == 200
        info = info_resp.json()
        assert info["sdk_available"] is True
        assert info["http_mounted"] is True
        assert info["tools_count"] == 11
        assert info["resources_count"] == 3
        assert info["prompts_count"] == 2
        assert "streamable_http" in info["client_configs"]
        assert "claude_desktop" in info["client_configs"]
        assert "cursor" in info["client_configs"]
        assert "vscode" in info["client_configs"]

        # 2. Register & scan database
        src_resp = client.post(
            "/api/v1/sources",
            json={
                "name": "org-db",
                "provider": "sqlite",
                "database_name": str(db_path),
                "secret_ref_uri": "none://",
            },
        )
        assert src_resp.status_code == 201
        src_id = src_resp.json()["id"]

        scan_resp = client.post(f"/api/v1/sources/{src_id}/scans", json={"trigger": "manual"})
        assert scan_resp.status_code == 201

        # 3. Call discovery & schema MCP tools
        dbs = client.post(
            "/api/v1/mcp/tools/call",
            json={"tool_name": "list_databases", "arguments": {}},
        )
        assert dbs.status_code == 200
        assert dbs.json()["ok"] is True
        assert dbs.json()["result"][0]["name"] == "org-db"

        tables = client.post(
            "/api/v1/mcp/tools/call",
            json={"tool_name": "list_tables", "arguments": {"source_id": src_id}},
        )
        assert tables.status_code == 200
        names = {t["name"] for t in tables.json()["result"]["items"]}
        assert names == {"departments", "staff"}

        desc = client.post(
            "/api/v1/mcp/tools/call",
            json={
                "tool_name": "describe_table",
                "arguments": {"source_id": src_id, "table_name": "staff"},
            },
        )
        assert desc.status_code == 200
        col_names = {c["name"] for c in desc.json()["result"]["columns"]}
        assert col_names == {"id", "full_name", "dept_id"}

        graph = client.post(
            "/api/v1/mcp/tools/call",
            json={"tool_name": "get_relationships", "arguments": {"source_id": src_id}},
        )
        assert graph.status_code == 200
        assert len(graph.json()["result"]["edges"]) >= 1

        ctx = client.post(
            "/api/v1/mcp/tools/call",
            json={
                "tool_name": "get_trusted_context",
                "arguments": {"source_id": src_id, "question": "staff by department"},
            },
        )
        assert ctx.status_code == 200
        assert len(ctx.json()["result"]["tables"]) >= 1

        search = client.post(
            "/api/v1/mcp/tools/call",
            json={
                "tool_name": "search_metadata",
                "arguments": {"source_id": src_id, "query": "full_name"},
            },
        )
        assert search.status_code == 200
        assert len(search.json()["result"]) >= 1

        # 4. Safe read-only SQL allowed
        ok_sql = client.post(
            "/api/v1/mcp/tools/call",
            json={
                "tool_name": "execute_readonly_sql",
                "arguments": {
                    "source_id": src_id,
                    "sql": "SELECT d.name, COUNT(*) AS cnt FROM staff s JOIN departments d ON s.dept_id = d.id GROUP BY d.name",
                },
            },
        )
        assert ok_sql.status_code == 200
        sql_res = ok_sql.json()["result"]
        assert sql_res["valid"] is True
        assert sql_res["row_count"] == 2

        # 5. Unsafe DDL & internal _udb_* tables blocked
        bad_drop = client.post(
            "/api/v1/mcp/tools/call",
            json={
                "tool_name": "execute_readonly_sql",
                "arguments": {"source_id": src_id, "sql": "DROP TABLE staff"},
            },
        )
        assert bad_drop.status_code == 200
        assert bad_drop.json()["result"]["blocked"] is True

        bad_meta = client.post(
            "/api/v1/mcp/tools/call",
            json={
                "tool_name": "execute_readonly_sql",
                "arguments": {"source_id": src_id, "sql": "SELECT * FROM _udb_data_sources"},
            },
        )
        assert bad_meta.status_code == 200
        assert bad_meta.json()["result"]["blocked"] is True

        # 6. Recent calls audit recorded
        after_info = client.get("/api/v1/mcp/info").json()
        assert len(after_info["recent_calls"]) >= 7


def test_mcp_streamable_http_protocol_handshake(tmp_path: Path) -> None:
    app = create_app(_test_settings(tmp_path))
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Host": "127.0.0.1:8000",
    }

    with TestClient(app) as client:
        # Both /mcp (no trailing slash) and /mcp/ must work without 307 redirect
        init_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest-client", "version": "1.0.0"},
            },
        }
        r_init = client.post("/mcp", json=init_payload, headers=headers, follow_redirects=False)
        assert r_init.status_code == 200, r_init.text
        init_json = r_init.json()
        assert init_json["result"]["serverInfo"]["name"] == "udip-database-intelligence"

        r_tools = client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers=headers,
        )
        assert r_tools.status_code == 200, r_tools.text
        tool_names = {t["name"] for t in r_tools.json()["result"]["tools"]}
        assert "list_databases" in tool_names
        assert "execute_readonly_sql" in tool_names
        assert "ask_database" in tool_names
        assert len(tool_names) == 11
