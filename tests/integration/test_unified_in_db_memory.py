"""Integration tests verifying unified metadata + chat memory inside the SAME source DB."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from rad_sdb.apps.api.main import create_app
from rad_sdb.core.config import Settings
from rad_sdb.core.secrets import DefaultSecretResolver, SecretRef
from rad_sdb.metadata.models import DataSource, ProviderType
from rad_sdb.storage.database import MetadataDatabase
from rad_sdb.storage.in_db_manager import build_in_db_url, check_storage_permissions


def _make_sqlite(path: Path, sql: str) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()
    return path


def _make_settings(tmp_path: Path, *, admin_token: str = "adm_uni_1") -> Settings:
    return Settings(
        environment="test",
        storage_mode="in_db",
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
    )


def test_unified_in_source_metadata_chat_summaries_and_isolation(tmp_path: Path) -> None:
    db_a = _make_sqlite(
        tmp_path / "school_a.db",
        """
        CREATE TABLE students (id INTEGER PRIMARY KEY, name TEXT, gender TEXT, dept TEXT);
        INSERT INTO students (name, gender, dept) VALUES
            ('Asha', 'F', 'CS'),
            ('Ben', 'M', 'EE'),
            ('Cia', 'F', 'CS');
        """,
    )
    db_b = _make_sqlite(
        tmp_path / "orders_b.db",
        """
        CREATE TABLE orders (id INTEGER PRIMARY KEY, item TEXT, total REAL);
        INSERT INTO orders (item, total) VALUES ('Book', 20.0);
        """,
    )
    settings = _make_settings(tmp_path)
    adm = {"Authorization": "Bearer adm_uni_1"}
    client = TestClient(create_app(settings=settings))

    # Connect two separate databases
    sa = client.post(
        "/api/v1/sources",
        headers=adm,
        json={"name": "School A", "provider": "sqlite", "database_name": str(db_a)},
    )
    assert sa.status_code == 201, sa.text
    src_a = sa.json()["id"]
    snap_a = client.post(f"/api/v1/sources/{src_a}/scans", headers=adm, json={}).json()["snapshot"]["id"]

    sb = client.post(
        "/api/v1/sources",
        headers=adm,
        json={"name": "Orders B", "provider": "sqlite", "database_name": str(db_b)},
    )
    assert sb.status_code == 201, sb.text
    src_b = sb.json()["id"]
    snap_b = client.post(f"/api/v1/sources/{src_b}/scans", headers=adm, json={}).json()["snapshot"]["id"]

    # Check storage permission probe endpoint
    chk = client.post(f"/api/v1/sources/{src_a}/storage-check", headers=adm)
    assert chk.status_code == 200
    assert chk.json()["ready"] is True

    # Verify ACTUAL tables created inside school_a.db
    conn_a = sqlite3.connect(db_a)
    try:
        tbls_a = {r[0] for r in conn_a.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {
            "students",
            "_udb_workspaces",
            "_udb_data_sources",
            "_udb_snapshots",
            "_udb_schema_objects",
            "_udb_column_defs",
            "_udb_chat_sessions",
            "_udb_chat_turns",
            "_udb_memory_summaries",
            "_udb_memory_context",
        } <= tbls_a
    finally:
        conn_a.close()

    # Create two projects bound to DB A and DB B
    pa = client.post(
        "/api/v1/projects",
        headers=adm,
        json={"name": "School App", "source_id": src_a, "active_snapshot_id": snap_a},
    ).json()
    pb = client.post(
        "/api/v1/projects",
        headers=adm,
        json={"name": "Orders App", "source_id": src_b, "active_snapshot_id": snap_b},
    ).json()
    client.put(
        f"/api/v1/projects/{pa['id']}/permissions",
        headers=adm,
        json={"tables": [{"table_name": "students", "is_allowed": True}]},
    )
    client.put(
        f"/api/v1/projects/{pb['id']}/permissions",
        headers=adm,
        json={"tables": [{"table_name": "orders", "is_allowed": True}]},
    )
    client.post(f"/api/v1/projects/{pa['id']}/status", headers=adm, json={"action": "activate"})
    client.post(f"/api/v1/projects/{pb['id']}/status", headers=adm, json={"action": "activate"})
    key_a = client.post(f"/api/v1/projects/{pa['id']}/api-keys", headers=adm, json={"name": "ka"}).json()["secret"]
    key_b = client.post(f"/api/v1/projects/{pb['id']}/api-keys", headers=adm, json={"name": "kb"}).json()["secret"]
    auth_a = {"Authorization": f"Bearer {key_a}"}
    auth_b = {"Authorization": f"Bearer {key_b}"}

    # Built-in AI Chat writes directly to school_a.db
    ask_r = client.post(
        f"/api/v1/sources/{src_a}/ask",
        headers=adm,
        json={"question": "count students", "session_id": "builtin-1"},
    )
    assert ask_r.status_code == 200, ask_r.text

    # External API creates session + sends 7 turns (> rolling_window=6) to trigger _udb_memory_summaries
    sid_a = client.post("/v1/sessions", headers=auth_a, json={"user": "u1", "title": "School Thread"}).json()["session_id"]
    for i in range(7):
        q = "hello" if i == 0 else ("count students" if i % 2 == 1 else "show students")
        r = client.post(
            "/v1/chat/completions",
            headers=auth_a,
            json={
                "session_id": sid_a,
                "user": "u1",
                "idempotency_key": f"turn-{i}",
                "messages": [{"role": "user", "content": q}],
                "stream": (i == 6),
            },
        )
        assert r.status_code == 200, r.text

    # Idempotency retry on turn-1 does NOT create a duplicate row in _udb_chat_turns
    dup = client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={
            "session_id": sid_a,
            "user": "u1",
            "idempotency_key": "turn-1",
            "messages": [{"role": "user", "content": "count students"}],
            "stream": False,
        },
    )
    assert dup.status_code == 200 and dup.json().get("idempotent_replay") is True

    # Cross-user and cross-DB isolation
    assert client.get(f"/v1/sessions/{sid_a}/messages?user=u2", headers=auth_a).status_code == 404
    assert client.get(f"/v1/sessions/{sid_a}/messages?user=u1", headers=auth_b).status_code == 404
    client.post(
        "/v1/chat/completions",
        headers=auth_b,
        json={"session_id": "shared-sid", "user": "u1", "messages": [{"role": "user", "content": "count orders"}], "stream": False},
    )

    # INSPECT ACTUAL DB TABLES DIRECTLY!
    conn_a = sqlite3.connect(db_a)
    try:
        sess_cnt = conn_a.execute("SELECT COUNT(*) FROM _udb_chat_sessions").fetchone()[0]
        turn_cnt = conn_a.execute(
            "SELECT COUNT(*) FROM _udb_chat_turns WHERE external_session_id = ?", (sid_a,)
        ).fetchone()[0]
        builtin_cnt = conn_a.execute(
            "SELECT COUNT(*) FROM _udb_chat_turns WHERE session_id = 'builtin-1'"
        ).fetchone()[0]
        sum_cnt = conn_a.execute("SELECT COUNT(*) FROM _udb_memory_summaries").fetchone()[0]
        ctx_cnt = conn_a.execute("SELECT COUNT(*) FROM _udb_memory_context").fetchone()[0]
        assert sess_cnt == 2  # builtin-1 + external sid_a
        assert turn_cnt == 7  # exact 7 turns, zero duplicate from idempotency retry!
        assert builtin_cnt == 1
        assert sum_cnt == 1  # rolling summary generated inside SAME source DB!
        assert ctx_cnt == 1  # context snapshot stored inside SAME source DB!
    finally:
        conn_a.close()

    # Verify control.db's project_chat_messages has ZERO rows (no duplicate central memory!)
    ctrl_conn = sqlite3.connect(tmp_path / "control.db")
    try:
        pcm_cnt = ctrl_conn.execute("SELECT COUNT(*) FROM project_chat_messages").fetchone()[0]
        assert pcm_cnt == 0
    finally:
        ctrl_conn.close()

    # Restart simulation: fresh app instance reads straight from school_a.db
    client2 = TestClient(create_app(settings=settings))
    after = client2.get(f"/v1/sessions/{sid_a}/messages?user=u1", headers=auth_a)
    assert after.status_code == 200
    assert len(after.json()["messages"]) == 14  # 7 turns * 2 messages
    admin_list = client2.get(f"/api/v1/projects/{pa['id']}/sessions", headers=adm).json()
    assert any(s["session_id"] == sid_a and s["message_count"] == 14 for s in admin_list)

    # DB B only has DB B's session (not DB A's)
    conn_b = sqlite3.connect(db_b)
    try:
        b_turns = conn_b.execute("SELECT COUNT(*) FROM _udb_chat_turns").fetchone()[0]
        assert b_turns == 1
    finally:
        conn_b.close()


def test_legacy_udb_chat_tables_upgrade_safely_without_data_loss(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_udb.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE _udb_chat_sessions (
                id VARCHAR(64) PRIMARY KEY,
                workspace_id VARCHAR(64) NOT NULL,
                source_id VARCHAR(64) NOT NULL,
                title VARCHAR(200) NOT NULL DEFAULT 'New Chat',
                created_at DATETIME,
                updated_at DATETIME
            );
            CREATE TABLE _udb_chat_turns (
                id VARCHAR(64) PRIMARY KEY,
                session_id VARCHAR(64) NOT NULL,
                workspace_id VARCHAR(64) NOT NULL,
                source_id VARCHAR(64) NOT NULL,
                question TEXT NOT NULL,
                normalized_question TEXT DEFAULT '',
                intent VARCHAR(32) DEFAULT 'data_query',
                sql TEXT DEFAULT '',
                referenced_tables_json TEXT DEFAULT '[]',
                response_summary TEXT DEFAULT '',
                structured_json TEXT DEFAULT '{}',
                summary_source VARCHAR(16) DEFAULT 'code',
                provider_used VARCHAR(64) DEFAULT 'builtin',
                model_used VARCHAR(128) DEFAULT '',
                snapshot_id VARCHAR(64) DEFAULT '',
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                tokens_per_sec FLOAT DEFAULT 0.0,
                duration_ms FLOAT DEFAULT 0.0,
                tokens_saved_pct FLOAT DEFAULT 0.0,
                reasoning_steps_json TEXT DEFAULT '[]',
                created_at DATETIME
            );
            INSERT INTO _udb_chat_sessions (id, workspace_id, source_id, title)
            VALUES ('old_s1', 'ws_default', 'src_old', 'Old Saved Chat');
            INSERT INTO _udb_chat_turns (id, session_id, workspace_id, source_id, question, response_summary)
            VALUES ('old_t1', 'old_s1', 'ws_default', 'src_old', 'how many users', 'Total: 12');
            """
        )
        conn.commit()
    finally:
        conn.close()

    mdb = MetadataDatabase(f"sqlite:///{db_path.as_posix()}")
    mdb.create_schema()
    mdb.dispose()

    conn = sqlite3.connect(db_path)
    try:
        scols = {r[1] for r in conn.execute("PRAGMA table_info(_udb_chat_sessions)").fetchall()}
        tcols = {r[1] for r in conn.execute("PRAGMA table_info(_udb_chat_turns)").fetchall()}
        assert {"project_id", "user_id", "external_session_id", "status", "message_count"} <= scols
        assert {"project_id", "user_id", "external_session_id", "seq", "idempotency_key", "assistant_content"} <= tcols
        assert conn.execute("SELECT title FROM _udb_chat_sessions WHERE id='old_s1'").fetchone()[0] == "Old Saved Chat"
        assert conn.execute("SELECT response_summary FROM _udb_chat_turns WHERE id='old_t1'").fetchone()[0] == "Total: 12"
    finally:
        conn.close()


def test_dedicated_storage_credential_used_for_in_db_url(tmp_path: Path) -> None:
    resolver = DefaultSecretResolver()
    src = DataSource(
        id="src_cred",
        workspace_id="ws_default",
        name="ERP",
        provider=ProviderType.MYSQL,
        host="127.0.0.1",
        port=3306,
        database_name="erp_db",
        username="rad_reader",
        secret_ref=SecretRef(uri="none://"),
        extra_options={
            "storage_username": "rad_meta_writer",
            "storage_secret_ref": "none://",
        },
    )
    url = build_in_db_url(src, resolver)
    assert url.username == "rad_meta_writer"  # type: ignore[union-attr]
    # Business source record keeps read-only rad_reader untouched
    assert src.username == "rad_reader"

    # Missing sqlite directory is flagged as not ready (no silent fallback)
    bad_src = DataSource(
        id="src_bad",
        workspace_id="ws_default",
        name="Missing",
        provider=ProviderType.SQLITE,
        database_name=str(tmp_path / "does_not_exist_dir" / "db.sqlite"),
    )
    res = check_storage_permissions(bad_src, resolver)
    assert res["ready"] is False
    assert "FILE_WRITE" in res["missing_permissions"]
