"""Smoke test for Motion-style Django dashboard views backed by mocked UDBClient."""

from __future__ import annotations

import os
from unittest.mock import patch

import django
from django.test import Client

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rad_sdb.apps.dashboard.settings")
django.setup()


class _FakeClient:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def list_sources(self):
        return [
            {
                "id": "src_1",
                "name": "test-db",
                "provider": "sqlite",
                "database_name": "test_source.db",
                "secret_ref": {"uri": "none://"},
                "read_only_verified": True,
                "active_snapshot_id": "snap_1",
            }
        ]

    def get_source(self, _source_id):
        return self.list_sources()[0]

    def list_providers(self):
        return ["sqlite", "mysql", "postgres"]

    def list_scans(self, _source_id):
        return [{"id": "run_1", "status": "succeeded", "trigger": "manual", "error_message": None}]

    def list_snapshots(self, _source_id):
        return [
            {
                "id": "snap_1",
                "version_number": 1,
                "status": "active",
                "object_count": 5,
                "column_count": 24,
                "content_hash": "abcdef123456",
            }
        ]

    def list_reference_models(self):
        return [
            {
                "id": "rmv_1",
                "model_id": "education-core",
                "version": "1.0.0",
                "domain": "education",
                "description": "School ontology",
                "content_hash": "123456abcdef",
                "concepts": [{"id": "academic_standard"}],
            }
        ]

    def list_review_queue(self, **_kwargs):
        return [
            {
                "id": "cand_1",
                "schema_name": "main",
                "object_name": "students",
                "column_name": "grade",
                "concept_id": "academic_standard",
                "concept_name": "Academic Standard",
                "confidence": 0.99,
                "status": "needs_review",
                "review_reason": "Awaiting review",
                "evidence": [
                    {"rule_name": "scoped_rule_match", "weight": 0.65, "detail": "matched students.grade"}
                ],
            }
        ]

    def get_graph(self, _snapshot_id):
        return {
            "snapshot_id": "snap_1",
            "nodes": [
                {
                    "id": "main.students",
                    "schema_name": "main",
                    "name": "students",
                    "object_type": "table",
                    "column_count": 5,
                }
            ],
            "edges": [],
        }

    def get_context(self, _snapshot_id):
        return {
            "snapshot_id": "snap_1",
            "tables": [],
            "declared_joins": [],
            "ambiguous_terms": {"grade": ["academic_standard", "exam_result_grade"]},
        }

    def list_objects(self, _snapshot_id, **_kwargs):
        return {
            "items": [
                {
                    "schema_name": "main",
                    "name": "students",
                    "object_type": "table",
                    "constraints": [],
                    "indexes": [],
                    "columns": [
                        {
                            "ordinal_position": 1,
                            "name": "grade",
                            "data_type": "INTEGER",
                            "nullable": False,
                            "is_primary_key": False,
                        }
                    ],
                }
            ],
            "total": 1,
        }

    def get_overview(self):
        return {
            "sources_count": 1,
            "snapshots_count": 2,
            "objects_count": 5,
            "columns_count": 25,
            "models_count": 1,
            "scan_total": 2,
            "scan_succeeded": 2,
            "scan_success_rate": 100.0,
            "mapping_counts": {"approved": 2, "needs_review": 2, "rejected": 0, "stale": 0},
            "mapping_total": 4,
            "table_sizes": [{"name": "students", "column_count": 6}],
            "recent_runs": [
                {
                    "id": "run_1",
                    "source_name": "test-db",
                    "status": "succeeded",
                    "trigger": "manual",
                    "snapshot_id": "snap_1",
                    "started_at": "2026-12-25T14:00:00Z",
                    "finished_at": "2026-12-25T14:00:01Z",
                    "error_message": None,
                }
            ],
        }

    def search(self, _snapshot_id, _q, **_kwargs):
        return [
            {
                "entity_type": "column",
                "object_name": "students",
                "column_name": "grade",
                "detail": "INTEGER",
            }
        ]

    def get_ai_config(self):
        return {
            "config": {
                "provider": "builtin",
                "model": "udb-deterministic-v1",
                "base_url": "",
                "secret_ref_uri": "none://",
                "temperature": 0.0,
                "max_rows": 200,
            },
            "has_api_key": False,
            "key_preview": None,
            "using_runtime_key": False,
            "presets": [
                {
                    "id": "builtin",
                    "label": "Local Planner",
                    "default_model": "udb-deterministic-v1",
                    "default_base_url": "",
                    "default_env_var": "",
                    "requires_key": False,
                    "description": "Zero-key local planner",
                }
            ],
            "store": [
                {
                    "id": "builtin",
                    "label": "Local Planner",
                    "default_model": "udb-deterministic-v1",
                    "default_base_url": "",
                    "default_env_var": "",
                    "requires_key": False,
                    "description": "Zero-key local planner",
                    "is_active": True,
                    "has_key": False,
                    "key_preview": None,
                }
            ],
        }

    def get_mcp_info(self):
        return {
            "server_name": "udip-database-intelligence",
            "version": "0.1.0",
            "sdk_available": True,
            "sdk_version": "1.30.0",
            "http_mounted": True,
            "http_url": "http://127.0.0.1:8000/mcp/",
            "stdio_command": "python -m rad_sdb.apps.mcp --transport stdio",
            "tools_count": 1,
            "resources_count": 1,
            "prompts_count": 1,
            "tools": [
                {
                    "name": "list_databases",
                    "title": "List Databases",
                    "category": "Discovery",
                    "description": "List connected databases",
                    "read_only": True,
                    "ast_guarded": False,
                    "input_schema": {"type": "object", "properties": {}, "required": []},
                    "example_args": {},
                }
            ],
            "resources": [
                {
                    "uri": "udip://databases",
                    "name": "Connected Databases",
                    "description": "JSON list of databases",
                    "mime_type": "application/json",
                }
            ],
            "prompts": [
                {
                    "name": "analyze_database",
                    "description": "Analyze database safely",
                    "arguments": [{"name": "source_id", "required": True}],
                }
            ],
            "client_configs": {
                "streamable_http": {
                    "label": "Universal Streamable HTTP",
                    "file_hint": "Any MCP client",
                    "json": '{"mcpServers":{"udip":{"url":"http://127.0.0.1:8000/mcp/"}}}',
                }
            },
            "recent_calls": [],
        }

    def call_mcp_tool(self, tool_name, arguments=None):
        return {"ok": True, "tool_name": tool_name, "duration_ms": 1.2, "result": self.list_sources()}

    def ask_source(self, _source_id, question, **_kwargs):
        return {
            "question": question,
            "sql": "SELECT COUNT(*) FROM students LIMIT 200",
            "columns": ["COUNT(*)"],
            "rows": [{"COUNT(*)": 3}],
            "row_count": 1,
            "response_summary": "Returned 1 row(s).",
            "reasoning_steps": ["Validated AST"],
            "provider_used": "builtin",
            "model_used": "udb-deterministic-v1",
            "pinned_snapshot_id": "snap_1",
            "duration_ms": 2.1,
            "validation": {"valid": True, "ast_checks": ["read_only_root"]},
        }


def test_dashboard_pages_render() -> None:
    client = Client()
    with patch("rad_sdb.apps.dashboard.views._client", return_value=_FakeClient()):
        for path in [
            "/",
            "/connections/",
            "/sources/src_1/",
            "/sources/src_1/diff/",
            "/snapshots/snap_1/catalog/",
            "/snapshots/snap_1/graph/",
            "/models/",
            "/review/",
            "/overview/",
            "/runs/",
            "/chat/",
            "/ai/",
            "/mcp/",
            "/settings/",
        ]:
            resp = client.get(path)
            assert resp.status_code == 200, f"{path} returned {resp.status_code}"

        assert b"test-db" in client.get("/").content
        assert b"RO Verified" in client.get("/connections/").content
        assert b"Academic Standard" in client.get("/review/").content
        assert b"Trusted Metadata Context Preview" in client.get("/sources/src_1/").content
        assert b"Hot-Swap" in client.get("/ai/").content
        assert b"UDIP MCP Server" in client.get("/mcp/").content
        mcp_call_resp = client.post(
            "/api/mcp/call/",
            data='{"tool_name":"list_databases","arguments":{}}',
            content_type="application/json",
        )
        assert mcp_call_resp.status_code == 200
        assert mcp_call_resp.json()["ok"] is True
        assert b"Ask your database safely" in client.get("/chat/").content
        search_resp = client.get("/api/search/?q=grade")
        assert search_resp.status_code == 200
        assert len(search_resp.json()["hits"]) >= 1
        chat_resp = client.post(
            "/api/chat/",
            data='{"source_id":"src_1","question":"count students"}',
            content_type="application/json",
        )
        assert chat_resp.status_code == 200
        assert chat_resp.json()["row_count"] == 1
