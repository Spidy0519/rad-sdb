"""Tests for RADClient runtime SDK, storage hardening, Ollama follow-ups, retention, and security fixes."""

from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rad_sdb import RADChatResponse, RADClient
from rad_sdb.agent.planner import _build_ollama_prompt
from rad_sdb.apps.api.main import create_app
from rad_sdb.apps.dashboard.project_views import _pop_once_key, _stash_once_key
from rad_sdb.core.config import Settings
from rad_sdb.intelligence.context_builder import MetadataContextPacket
from rad_sdb.sdk.client import UDBAPIError
from rad_sdb.storage.database import MetadataDatabase


def _make_sqlite(path: Path, sql: str) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()
    return path


def _settings(
    tmp_path: Path,
    *,
    storage_mode: str,
    admin_token: str,
    persist_sample_rows: bool = True,
    chat_retention_days: int = 0,
) -> Settings:
    return Settings(
        environment="test",
        storage_mode=storage_mode,
        allow_legacy_separate=(storage_mode == "separate"),
        metadata_db_url=f"sqlite:///{(tmp_path / 'metadata.db').as_posix()}",
        connections_registry_path=str(tmp_path / "connections.json"),
        control_db_url=f"sqlite:///{(tmp_path / 'control.db').as_posix()}",
        secret_files_dir=str(tmp_path / "secrets"),
        ai_config_path=str(tmp_path / "ai.json"),
        ai_env_path=None,
        api_tokens=json.dumps(
            {admin_token: {"user_id": "admin1", "workspace_ids": ["ws_default"], "roles": ["admin"]}}
        ),
        allow_local_no_auth=False,
        prefer_os_keyring=False,
        auto_detect_schema_drift=False,
        persist_chat_sample_rows=persist_sample_rows,
        chat_retention_days=chat_retention_days,
    )


def _provision_project(
    tc: TestClient, adm: dict[str, str], name: str, db_path: Path, table: str
) -> tuple[str, str]:
    src = tc.post(
        "/api/v1/sources",
        headers=adm,
        json={"name": f"{name} DB", "provider": "sqlite", "database_name": str(db_path)},
    )
    assert src.status_code == 201, src.text
    src_id = src.json()["id"]
    scan = tc.post(f"/api/v1/sources/{src_id}/scans", headers=adm, json={})
    assert scan.status_code == 201, scan.text
    snap_id = scan.json()["snapshot"]["id"]
    proj = tc.post(
        "/api/v1/projects",
        headers=adm,
        json={
            "name": name,
            "source_id": src_id,
            "active_snapshot_id": snap_id,
            "expose_response": True,
            "expose_sql": True,
            "expose_tables": True,
        },
    )
    assert proj.status_code in (200, 201), proj.text
    pid = proj.json()["id"]
    perm = tc.put(
        f"/api/v1/projects/{pid}/permissions",
        headers=adm,
        json={"tables": [{"schema_name": "main", "table_name": table, "is_allowed": True}]},
    )
    assert perm.status_code == 200, perm.text
    act = tc.post(f"/api/v1/projects/{pid}/status", headers=adm, json={"action": "activate"})
    assert act.status_code == 200, act.text
    key_resp = tc.post(
        f"/api/v1/projects/{pid}/api-keys",
        headers=adm,
        json={"name": "sdk-key", "scopes": ["chat"]},
    )
    assert key_resp.status_code == 201, key_resp.text
    return pid, key_resp.json()["secret"]


def test_rad_client_separate_mode_restart_persistence_and_isolation(tmp_path: Path) -> None:
    db_a = _make_sqlite(
        tmp_path / "sales_a.db",
        "CREATE TABLE sales (id INTEGER PRIMARY KEY, month TEXT, amount REAL);"
        "INSERT INTO sales (month, amount) VALUES ('Jan', 100.0), ('Dec', 250.0);",
    )
    db_b = _make_sqlite(
        tmp_path / "items_b.db",
        "CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT);"
        "INSERT INTO items (title) VALUES ('Widget');",
    )
    tok = secrets.token_urlsafe(18)
    adm = {"Authorization": f"Bearer {tok}"}
    settings = _settings(tmp_path, storage_mode="separate", admin_token=tok)

    tc1 = TestClient(create_app(settings=settings))
    pid_a, key_a = _provision_project(tc1, adm, "SalesProj", db_a, "sales")
    _pid_b, key_b = _provision_project(tc1, adm, "ItemsProj", db_b, "items")

    rad_a = RADClient(api_key=key_a, client=tc1)
    rad_b = RADClient(api_key=key_b, client=tc1)

    assert rad_a.project_info()["project_id"] == pid_a
    assert rad_a.catalog_status()["ready"] is True

    created = rad_a.create_session(session_id="user_001", title="Monthly Sales")
    assert created["session_id"] == "user_001"

    r1 = rad_a.chat("Show sales", session_id="user_001", idempotency_key="idem-1")
    assert isinstance(r1, RADChatResponse)
    assert r1.session_id == "user_001"
    assert r1.answer
    assert r1.idempotent_replay is False

    # Retry with same idempotency_key must replay without adding duplicate turns
    r1_dup = rad_a.chat("Show sales", session_id="user_001", idempotency_key="idem-1")
    assert r1_dup.idempotent_replay is True
    assert r1_dup.assistant_message_id == r1.assistant_message_id

    # Cross-project isolation: Project B cannot see or delete Project A's session
    assert rad_b.list_sessions()["total"] == 0
    with pytest.raises(UDBAPIError) as exc_info:
        rad_b.get_messages("user_001")
    assert exc_info.value.status_code == 404

    # Simulate full server restart against same control.db + metadata.db
    tc2 = TestClient(create_app(settings=settings))
    rad_a2 = RADClient(api_key=key_a, client=tc2)
    hist = rad_a2.get_messages("user_001")
    assert hist["total"] == 2
    assert rad_a2.rename_session("user_001", "Sales Q1")["title"] == "Sales Q1"

    # Convenience 'message' field on POST /v1/chat/completions
    conv = tc2.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key_a}"},
        json={"message": "How many rows in sales", "session_id": "user_001"},
    )
    assert conv.status_code == 200, conv.text
    assert conv.headers.get("Server-Timing")

    # Prune with retention_days=0 leaves session intact; deleting removes it
    prune0 = tc2.post(
        f"/api/v1/projects/{pid_a}/sessions/prune",
        headers=adm,
        json={"retention_days": 0},
    )
    assert prune0.status_code == 200 and prune0.json()["deleted_sessions"] == 0
    assert rad_a2.delete_session("user_001")["deleted"] is True
    assert rad_a2.list_sessions()["total"] == 0


def test_in_db_constraints_context_sample_row_toggle_and_prune(tmp_path: Path) -> None:
    db_path = _make_sqlite(
        tmp_path / "unified.db",
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, total REAL);"
        "INSERT INTO orders (total) VALUES (42.5), (99.0);",
    )
    tok = secrets.token_urlsafe(18)
    adm = {"Authorization": f"Bearer {tok}"}
    settings = _settings(
        tmp_path,
        storage_mode="in_db",
        admin_token=tok,
        persist_sample_rows=False,
    )
    tc = TestClient(create_app(settings=settings))
    pid, key = _provision_project(tc, adm, "UnifiedProj", db_path, "orders")

    rad = RADClient(api_key=key, client=tc)
    resp = rad.chat("Show orders", session_id="s_uni")
    assert resp.answer

    # Inspect tables directly inside the connected SQLite DB
    conn = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"_udb_chat_sessions", "_udb_chat_turns", "_udb_memory_context", "_udb_memory_summaries"} <= tables

        # Verify persist_chat_sample_rows=False stripped sample_rows while keeping schema/row_count
        raw_tmeta = conn.execute("SELECT table_meta_json FROM _udb_chat_turns LIMIT 1").fetchone()[0]
        tmeta = json.loads(raw_tmeta)
        assert tmeta["sample_rows"] == []
        assert tmeta["row_count"] == 2

        # Verify enriched session_state context JSON
        raw_ctx = conn.execute(
            "SELECT context_value_json FROM _udb_memory_context WHERE context_key='session_state'"
        ).fetchone()[0]
        ctx_val = json.loads(raw_ctx)
        assert ctx_val["last_seq"] == 1
        assert "last_normalized_question" in ctx_val

        # Verify unique index on non-null idempotency_key exists
        idx_names = {r[1] for r in conn.execute("PRAGMA index_list('_udb_chat_turns')").fetchall()}
        assert "uq_udb_ct_sess_idemp_nn" in idx_names

        # Backdate session to test retention pruning
        old_ts = (datetime.now(UTC) - timedelta(days=45)).isoformat()
        conn.execute("UPDATE _udb_chat_sessions SET updated_at = ?", (old_ts,))
        conn.commit()
    finally:
        conn.close()

    prune = tc.post(
        f"/api/v1/projects/{pid}/sessions/prune",
        headers=adm,
        json={"retention_days": 30},
    )
    assert prune.status_code == 200, prune.text
    assert prune.json()["deleted_sessions"] == 1


def test_independent_metadata_and_chat_schema_init(tmp_path: Path) -> None:
    db_path = tmp_path / "split_init.db"
    mdb = MetadataDatabase(f"sqlite:///{db_path.as_posix()}")
    try:
        mdb.ensure_metadata_tables()
        conn = sqlite3.connect(db_path)
        tbls_meta = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.close()
        assert "_udb_snapshots" in tbls_meta
        assert "_udb_chat_sessions" not in tbls_meta

        mdb.ensure_chat_tables()
        conn = sqlite3.connect(db_path)
        tbls_all = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.close()
        assert {"_udb_chat_sessions", "_udb_chat_turns", "_udb_memory_summaries", "_udb_memory_context"} <= tbls_all
    finally:
        mdb.dispose()


def test_ollama_prompt_includes_fenced_followup_history() -> None:
    ctx = MetadataContextPacket(
        snapshot_id="snap_1",
        reference_model_version_id=None,
        tables=(),
        compact_ddl="sales(id,month,amount)",
    )
    _sys, prompt = _build_ollama_prompt(
        "Now show only January.",
        ctx,
        "mysql",
        database_name="shop",
        conversation_history="1. Q: Show total sales\n   SQL: SELECT SUM(amount) FROM sales",
    )
    assert "<untrusted_conversation_history>" in prompt
    assert "SELECT SUM(amount) FROM sales" in prompt
    assert prompt.endswith("Question: Now show only January.")


def test_once_key_stash_never_replays_or_leaks_across_projects() -> None:
    tok = _stash_once_key("proj_1", {"secret": "rad_pk_test_secret_value"})
    assert tok != "rad_pk_test_secret_value"
    assert _pop_once_key("proj_2", tok) is None
    # Single-read: entry already popped
    assert _pop_once_key("proj_1", tok) is None
    tok2 = _stash_once_key("proj_1", {"secret": "rad_pk_another_value"})
    got = _pop_once_key("proj_1", tok2)
    assert got == {"secret": "rad_pk_another_value"}
    assert _pop_once_key("proj_1", tok2) is None
