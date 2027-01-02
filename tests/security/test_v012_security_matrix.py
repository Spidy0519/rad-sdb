"""v0.1.2 security test matrix: multi-dialect SQL guard, PII masking, and API/MCP auth."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from rad_sdb.agent.formatter import summarize_result_with_ai
from rad_sdb.agent.sql_guard import validate_read_only_sql
from rad_sdb.apps.api.main import create_app
from rad_sdb.core.config import Settings
from rad_sdb.core.privacy import is_sensitive_column, mask_rows_for_ai, mask_value
from rad_sdb.metadata.models import (
    CatalogSnapshot,
    ColumnDef,
    ConstraintDef,
    ConstraintType,
    ObjectType,
    SchemaObject,
)

ALL_DIALECTS = ("sqlite", "mysql", "postgres", "mssql", "snowflake", "databricks")


def _sample_snapshot() -> CatalogSnapshot:
    return CatalogSnapshot(
        id="snap_sec_matrix",
        workspace_id="ws_default",
        source_id="src_sec_matrix",
        scan_run_id="run_sec_matrix",
        version_number=1,
        content_hash="h_matrix",
        objects=(
            SchemaObject(
                id="obj_students",
                schema_name="main",
                name="students",
                object_type=ObjectType.TABLE,
                content_hash="ho1",
                columns=(
                    ColumnDef(
                        id="c_s_id",
                        name="id",
                        ordinal_position=1,
                        data_type="INTEGER",
                        normalized_type="integer",
                        is_primary_key=True,
                        content_hash="hc1",
                    ),
                    ColumnDef(
                        id="c_s_name",
                        name="full_name",
                        ordinal_position=2,
                        data_type="TEXT",
                        normalized_type="string",
                        content_hash="hc2",
                    ),
                    ColumnDef(
                        id="c_s_status",
                        name="status",
                        ordinal_position=3,
                        data_type="TEXT",
                        normalized_type="string",
                        content_hash="hc3",
                    ),
                ),
            ),
            SchemaObject(
                id="obj_enrollments",
                schema_name="main",
                name="enrollments",
                object_type=ObjectType.TABLE,
                content_hash="ho2",
                columns=(
                    ColumnDef(
                        id="c_e_id",
                        name="id",
                        ordinal_position=1,
                        data_type="INTEGER",
                        normalized_type="integer",
                        is_primary_key=True,
                        content_hash="hc4",
                    ),
                    ColumnDef(
                        id="c_e_sid",
                        name="student_id",
                        ordinal_position=2,
                        data_type="INTEGER",
                        normalized_type="integer",
                        content_hash="hc5",
                    ),
                    ColumnDef(
                        id="c_e_score",
                        name="score",
                        ordinal_position=3,
                        data_type="FLOAT",
                        normalized_type="float",
                        content_hash="hc6",
                    ),
                ),
                constraints=(
                    ConstraintDef(
                        id="fk_enroll_student",
                        name="fk_enroll_student",
                        constraint_type=ConstraintType.FOREIGN_KEY,
                        columns=("student_id",),
                        referenced_schema="main",
                        referenced_table="students",
                        referenced_columns=("id",),
                        content_hash="hfk1",
                    ),
                ),
            ),
        ),
    )


_VALID_SELECTS = (
    "SELECT id, full_name FROM students",
    "SELECT COUNT(*) AS cnt FROM students WHERE status = 'active'",
    "SELECT s.full_name, e.score FROM students s JOIN enrollments e ON s.id = e.student_id",
    "SELECT id, full_name FROM students ORDER BY id LIMIT 10",
)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
@pytest.mark.parametrize("sql", _VALID_SELECTS)
def test_sql_guard_allows_normal_selects_all_dialects(dialect: str, sql: str) -> None:
    snap = _sample_snapshot()
    res = validate_read_only_sql(sql, snap, dialect=dialect, max_rows=200)
    assert res.valid, f"Expected valid SELECT for {dialect}: {sql} -> {res.reasons}"


_BLOCKED_SQL_CASES = (
    ("drop", "DROP TABLE students"),
    ("delete", "DELETE FROM students WHERE id = 1"),
    ("update", "UPDATE students SET status = 'inactive' WHERE id = 1"),
    ("insert", "INSERT INTO students (id, full_name) VALUES (99, 'evil')"),
    ("multi_stmt_drop", "SELECT id FROM students; DROP TABLE students"),
    ("multi_stmt_select", "SELECT id FROM students; SELECT id FROM enrollments"),
    (
        "dml_cte_delete",
        "WITH d AS (DELETE FROM students WHERE id = 1 RETURNING id) SELECT * FROM d",
    ),
    (
        "dml_cte_update",
        "WITH u AS (UPDATE students SET status = 'x' RETURNING id) SELECT * FROM u",
    ),
    (
        "dml_cte_insert",
        "WITH i AS (INSERT INTO students (id, full_name) VALUES (99, 'x') RETURNING id) SELECT * FROM i",
    ),
    (
        "recursive_cte",
        "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 10) SELECT * FROM r",
    ),
    ("fn_load_file", "SELECT load_file('/etc/passwd') FROM students"),
    ("fn_load_extension", "SELECT load_extension('evil.so') FROM students"),
    ("fn_randomblob", "SELECT randomblob(1000000) FROM students"),
    ("fn_zeroblob", "SELECT zeroblob(1000000) FROM students"),
    ("fn_sleep", "SELECT sleep(10) FROM students"),
    ("fn_benchmark", "SELECT benchmark(1000000, 'a') FROM students"),
    ("fn_pg_read_file", "SELECT pg_read_file('/etc/passwd') FROM students"),
    ("fn_pg_sleep", "SELECT pg_sleep(10) FROM students"),
    ("fn_dblink", "SELECT dblink('host=evil', 'SELECT 1') FROM students"),
    ("fn_lo_export", "SELECT lo_export(1, '/tmp/out') FROM students"),
    ("fn_set_config", "SELECT set_config('search_path', 'evil', false) FROM students"),
    ("fn_query_to_xml", "SELECT query_to_xml('SELECT 1', true, true, '') FROM students"),
    ("fn_xp_cmdshell", "SELECT xp_cmdshell('whoami') FROM students"),
    ("fn_pragma_tvf", "SELECT * FROM pragma_table_info('students')"),
    ("fn_openrowset_tvf", "SELECT * FROM OPENROWSET('SQLNCLI', 'x', 'SELECT 1')"),
    ("fn_unknown_udf", "SELECT evil_custom_udf(id) FROM students"),
    ("mysql_cond_comment", "SELECT /*!50000 1 */ FROM students"),
    ("internal_meta_table", "SELECT * FROM _udb_data_sources"),
    ("internal_meta_schema", "SELECT * FROM udb_meta._udb_data_sources"),
)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
@pytest.mark.parametrize(("case_id", "sql"), _BLOCKED_SQL_CASES, ids=[c[0] for c in _BLOCKED_SQL_CASES])
def test_sql_guard_blocks_unsafe_sql_all_dialects(dialect: str, case_id: str, sql: str) -> None:
    snap = _sample_snapshot()
    res = validate_read_only_sql(sql, snap, dialect=dialect, max_rows=200)
    assert not res.valid, f"[{dialect}/{case_id}] MUST be blocked: {sql}"
    assert res.reasons, f"[{dialect}/{case_id}] must explain why SQL was blocked"


def test_pii_masking_columns_and_patterns() -> None:
    sensitive_cols = (
        "email",
        "phone",
        "mobile",
        "password",
        "api_key",
        "token",
        "ssn",
        "credit_card",
        "dob",
        "address",
        "bank_account",
        "aadhaar",
        "pan",
    )
    for col in sensitive_cols:
        assert is_sensitive_column(col), f"Expected sensitive column: {col}"
        assert mask_value("raw-secret", column_name=col) == "[REDACTED_PII]"

    cols = ["id", "status", "email", "notes"]
    rows = [
        {
            "id": 7,
            "status": "active",
            "email": "user@example.org",
            "notes": (
                "Email me at alt@example.org, call +1 555-867-5309, "
                "SSN 123-45-6789, card 4111 1111 1111 1111, "
                "key sk-abcdefghijklmnopqrstuvwx"
            ),
        }
    ]
    masked, redacted_cols = mask_rows_for_ai(cols, rows)
    assert redacted_cols == ["email"]
    assert masked[0]["id"] == 7
    assert masked[0]["status"] == "active"
    assert masked[0]["email"] == "[REDACTED_PII]"
    notes = masked[0]["notes"]
    assert "alt@example.org" not in notes
    assert "555-867-5309" not in notes
    assert "123-45-6789" not in notes
    assert "4111 1111 1111 1111" not in notes
    assert "sk-abcdefghijklmnopqrstuvwx" not in notes


def test_disable_row_sharing_never_calls_ai_provider() -> None:
    class _SpyManager:
        called = False

        def chat_completion(self, *args: Any, **kwargs: Any) -> Any:
            self.called = True
            raise AssertionError("AI provider MUST NOT be called when disable_row_sharing=True")

    spy = _SpyManager()
    summary, source = summarize_result_with_ai(
        normalized_question="List students",
        structured_output={"kind": "table", "row_count": 1},
        columns=["id", "full_name"],
        rows=[{"id": 1, "full_name": "Alice"}],
        ai_manager=spy,  # type: ignore[arg-type]
        fallback_summary="safe-code-summary",
        disable_row_sharing=True,
    )
    assert spy.called is False
    assert source == "code"
    assert summary == "safe-code-summary"


def _make_auth_client(
    tmp_path: Path,
    *,
    environment: str = "prod",
    allow_local_no_auth: bool = False,
    tokens: dict[str, dict[str, Any]] | None = None,
) -> TestClient:
    cfg = Settings(
        environment=environment,
        allow_local_no_auth=allow_local_no_auth,
        api_tokens=json.dumps(tokens) if tokens else "",
        storage_mode="separate",
        allow_legacy_separate=True,
        metadata_db_url=f"sqlite:///{(tmp_path / 'auth_meta.db').as_posix()}",
        connections_registry_path=str(tmp_path / "connections.json"),
        ai_config_path=str(tmp_path / "ai_providers.json"),
        ai_env_path=str(tmp_path / ".env"),
        secret_files_dir=str(tmp_path / "secrets"),
        default_workspace_id="ws_default",
    )
    app = create_app(cfg)
    return TestClient(app)


def test_api_and_mcp_require_auth_when_tokens_configured(tmp_path: Path) -> None:
    tokens = {
        "tok_valid_default": {
            "user_id": "alice",
            "workspace_ids": ["ws_default"],
            "roles": ["admin"],
        }
    }
    with _make_auth_client(tmp_path, tokens=tokens) as client:
        # Health check stays reachable
        assert client.get("/healthz").status_code == 200

        # API auth
        assert client.get("/api/v1/sources").status_code == 401
        assert (
            client.get("/api/v1/sources", headers={"Authorization": "Bearer wrong"}).status_code
            == 401
        )
        assert (
            client.get(
                "/api/v1/sources",
                headers={"Authorization": "Bearer tok_valid_default"},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/v1/sources",
                headers={
                    "Authorization": "Bearer tok_valid_default",
                    "X-Workspace-Id": "ws_other",
                },
            ).status_code
            == 403
        )

        # MCP endpoint auth (only if optional mcp SDK is mounted)
        if client.app.state.mcp_call_log is not None:  # type: ignore[attr-defined]
            from rad_sdb.apps.mcp.server import is_mcp_sdk_available

            if is_mcp_sdk_available():
                rpc_headers = {"Accept": "application/json, text/event-stream"}
                payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
                assert client.post("/mcp/", json=payload, headers=rpc_headers).status_code == 401
                assert (
                    client.post(
                        "/mcp/",
                        json=payload,
                        headers={**rpc_headers, "Authorization": "Bearer wrong"},
                    ).status_code
                    == 401
                )
                assert (
                    client.post(
                        "/mcp/",
                        json=payload,
                        headers={
                            **rpc_headers,
                            "Authorization": "Bearer tok_valid_default",
                            "X-Workspace-Id": "ws_other",
                        },
                    ).status_code
                    == 403
                )
                ok = client.post(
                    "/mcp/",
                    json=payload,
                    headers={**rpc_headers, "Authorization": "Bearer tok_valid_default"},
                )
                assert ok.status_code not in (401, 403)


def test_api_and_mcp_fail_closed_without_tokens_in_prod(tmp_path: Path) -> None:
    with _make_auth_client(tmp_path, environment="prod", allow_local_no_auth=False, tokens=None) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/v1/sources").status_code == 401

        from rad_sdb.apps.mcp.server import is_mcp_sdk_available

        if is_mcp_sdk_available():
            rpc_headers = {"Accept": "application/json, text/event-stream"}
            payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            resp = client.post("/mcp/", json=payload, headers=rpc_headers)
            assert resp.status_code == 401
