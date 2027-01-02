"""End-to-end tests for centralized RAD-SDB chat memory, /v1/sessions*, isolation, and migration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from rad_sdb.apps.api.main import create_app
from rad_sdb.apps.api.project_auth import sign_user_assertion
from rad_sdb.core.config import Settings
from rad_sdb.storage.control_db import ControlDatabase


def _make_db(path: Path, sql: str) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()
    return path


def _make_settings(tmp_path: Path, *, admin_token: str | None = None) -> Settings:
    api_tokens = (
        json.dumps({admin_token: {"user_id": "admin1", "workspace_ids": ["ws_default"], "roles": ["admin"]}})
        if admin_token
        else ""
    )
    return Settings(
        environment="test",
        storage_mode="in_db",
        connections_registry_path=str(tmp_path / "connections.json"),
        control_db_url=f"sqlite:///{(tmp_path / 'control.db').as_posix()}",
        secret_files_dir=str(tmp_path / "secrets"),
        ai_config_path=str(tmp_path / "ai.json"),
        ai_env_path=None,
        api_tokens=api_tokens,
        allow_local_no_auth=not bool(admin_token),
        prefer_os_keyring=False,
        auto_detect_schema_drift=False,
    )


def _setup_project(
    client: TestClient,
    adm: dict[str, str],
    name: str,
    db_path: Path,
    allowed_table: str,
) -> tuple[str, str]:
    s_resp = client.post(
        "/api/v1/sources",
        headers=adm,
        json={"name": f"{name} DB", "provider": "sqlite", "database_name": str(db_path)},
    )
    assert s_resp.status_code == 201, s_resp.text
    src_id = s_resp.json()["id"]
    scan_resp = client.post(f"/api/v1/sources/{src_id}/scans", headers=adm, json={})
    assert scan_resp.status_code == 201, scan_resp.text
    snap_id = scan_resp.json()["snapshot"]["id"]

    proj = client.post(
        "/api/v1/projects",
        headers=adm,
        json={"name": name, "source_id": src_id, "active_snapshot_id": snap_id},
    ).json()
    pid = proj["id"]
    assert (
        client.put(
            f"/api/v1/projects/{pid}/permissions",
            headers=adm,
            json={"tables": [{"table_name": allowed_table, "is_allowed": True}]},
        ).status_code
        == 200
    )
    assert client.post(f"/api/v1/projects/{pid}/status", headers=adm, json={"action": "activate"}).status_code == 200
    key = client.post(f"/api/v1/projects/{pid}/api-keys", headers=adm, json={"name": f"{name}-k"}).json()["secret"]
    return pid, key


def test_legacy_session_mapping_schema_upgrades_safely(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_sess.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE project_session_mappings (
                id VARCHAR(64) PRIMARY KEY,
                project_id VARCHAR(64) NOT NULL,
                external_user_id VARCHAR(200) NOT NULL DEFAULT '_shared',
                external_session_id VARCHAR(128) NOT NULL,
                internal_session_id VARCHAR(255) NOT NULL UNIQUE,
                source_id VARCHAR(64) NOT NULL,
                snapshot_id VARCHAR(64),
                created_at DATETIME,
                last_used_at DATETIME
            )
            """
        )
        conn.execute(
            """
            INSERT INTO project_session_mappings
                (id, project_id, external_user_id, external_session_id, internal_session_id, source_id, created_at, last_used_at)
            VALUES
                ('psm_old', 'proj_1', 'u1', 's1', 'int_s1', 'src_1', '2027-01-01T00:00:00', '2027-01-01T01:00:00')
            """
        )
        conn.commit()
    finally:
        conn.close()

    cdb = ControlDatabase(f"sqlite:///{db_path.as_posix()}")
    cdb.create_schema()
    cdb.dispose()

    conn = sqlite3.connect(db_path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(project_session_mappings)").fetchall()}
        assert {"title", "rolling_summary", "message_count", "last_message_preview", "updated_at"} <= cols
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "project_chat_messages" in tables
        row = conn.execute("SELECT id, title, message_count, updated_at FROM project_session_mappings").fetchone()
        assert row[0] == "psm_old"
        assert row[1] == "New conversation"
        assert row[2] == 0
        assert row[3] is not None
    finally:
        conn.close()


def test_centralized_sessions_isolation_streaming_legacy_idempotency_and_restart(tmp_path: Path) -> None:
    db_a = _make_db(
        tmp_path / "emp_a.db",
        """
        CREATE TABLE employees (id INTEGER PRIMARY KEY, name TEXT, gender TEXT, dept TEXT);
        INSERT INTO employees (name, gender, dept) VALUES
            ('Alice', 'F', 'Engineering'),
            ('Bob', 'M', 'Sales'),
            ('Carol', 'F', 'HR');
        """,
    )
    db_b = _make_db(
        tmp_path / "orders_b.db",
        """
        CREATE TABLE orders (id INTEGER PRIMARY KEY, item TEXT, amount REAL);
        INSERT INTO orders (item, amount) VALUES ('Widget', 10.0);
        """,
    )
    settings = _make_settings(tmp_path, admin_token="adm_tok_99")
    adm = {"Authorization": "Bearer adm_tok_99"}
    client = TestClient(create_app(settings=settings))

    pid_a, key_a = _setup_project(client, adm, "HR App", db_a, "employees")
    _pid_b, key_b = _setup_project(client, adm, "Orders App", db_b, "orders")
    auth_a = {"Authorization": f"Bearer {key_a}"}
    auth_b = {"Authorization": f"Bearer {key_b}"}

    # Test A: Create session + first message persisted centrally
    s_create = client.post("/v1/sessions", headers=auth_a, json={"user": "user-1", "title": "HR Chat"})
    assert s_create.status_code == 201, s_create.text
    sid_1 = s_create.json()["session_id"]

    c1 = client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={
            "model": "rad-project",
            "session_id": sid_1,
            "user": "user-1",
            "idempotency_key": "req-u1-1",
            "messages": [{"role": "user", "content": "count employees"}],
            "stream": False,
        },
    )
    assert c1.status_code == 200, c1.text
    j1 = c1.json()
    assert j1["session_id"] == sid_1
    assert j1["user_message_id"].startswith(("msg_", "turn_"))
    assert j1["assistant_message_id"].startswith(("msg_", "turn_"))

    # Idempotency retry returns same message IDs with ZERO duplication
    c1_retry = client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={
            "model": "rad-project",
            "session_id": sid_1,
            "user": "user-1",
            "idempotency_key": "req-u1-1",
            "messages": [{"role": "user", "content": "count employees"}],
            "stream": False,
        },
    )
    assert c1_retry.status_code == 200
    assert c1_retry.json()["idempotent_replay"] is True
    assert c1_retry.json()["assistant_message_id"] == j1["assistant_message_id"]

    # Test B: Follow-up message (latest message only) stays in same session
    c2 = client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={
            "model": "rad-project",
            "session_id": sid_1,
            "user": "user-1",
            "messages": [{"role": "user", "content": "show employees"}],
            "stream": False,
        },
    )
    assert c2.status_code == 200, c2.text
    hist_1 = client.get(f"/v1/sessions/{sid_1}/messages?user=user-1", headers=auth_a)
    assert hist_1.status_code == 200
    msgs_1 = hist_1.json()["messages"]
    assert len(msgs_1) == 4
    assert [m["role"] for m in msgs_1] == ["user", "assistant", "user", "assistant"]
    # Access Policy default OFF -> sql/table_meta/structured_output/trace must NOT leak!
    assert "sql" not in msgs_1[1]
    assert "table_meta" not in msgs_1[1]
    assert "trace" not in msgs_1[1]

    # Test C: Multiple conversations remain isolated
    sid_2 = client.post("/v1/sessions", headers=auth_a, json={"user": "user-1"}).json()["session_id"]
    sid_3 = client.post("/v1/sessions", headers=auth_a, json={"user": "user-1"}).json()["session_id"]
    assert len({sid_1, sid_2, sid_3}) == 3
    client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={"session_id": sid_2, "user": "user-1", "messages": [{"role": "user", "content": "hello"}], "stream": False},
    )
    assert len(client.get(f"/v1/sessions/{sid_2}/messages?user=user-1", headers=auth_a).json()["messages"]) == 2
    assert len(client.get(f"/v1/sessions/{sid_3}/messages?user=user-1", headers=auth_a).json()["messages"]) == 0

    # Test D: Same session_id under DIFFERENT users has zero collision or cross-access
    client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={"session_id": "shared-name", "user": "alice", "messages": [{"role": "user", "content": "hello"}], "stream": False},
    )
    client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={"session_id": "shared-name", "user": "bob", "messages": [{"role": "user", "content": "count employees"}], "stream": False},
    )
    alice_msgs = client.get("/v1/sessions/shared-name/messages?user=alice", headers=auth_a).json()["messages"]
    bob_msgs = client.get("/v1/sessions/shared-name/messages?user=bob", headers=auth_a).json()["messages"]
    assert alice_msgs[0]["content"] == "hello"
    assert bob_msgs[0]["content"] == "count employees"
    # User-2 cannot read user-1's private session
    assert client.get(f"/v1/sessions/{sid_1}/messages?user=user-2", headers=auth_a).status_code == 404

    # Test E & J: Project B API key cannot list/read/delete Project A's session
    assert client.get(f"/v1/sessions/{sid_1}/messages?user=user-1", headers=auth_b).status_code == 404
    assert client.delete(f"/v1/sessions/{sid_1}?user=user-1", headers=auth_b).status_code == 404
    assert client.get("/v1/sessions?user=user-1", headers=auth_b).json()["total"] == 0

    # Test missing session_id auto-generates and returns one
    auto_r = client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={"user": "user-auto", "messages": [{"role": "user", "content": "hello"}], "stream": False},
    )
    assert auto_r.status_code == 200
    auto_sid = auto_r.json()["session_id"]
    assert auto_sid.startswith("ses_")

    # Test H: Streaming SSE persists messages identically
    sse_r = client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={"session_id": sid_3, "user": "user-1", "messages": [{"role": "user", "content": "hello"}], "stream": True},
    )
    assert sse_r.status_code == 200
    assert "data: [DONE]" in sse_r.text
    assert len(client.get(f"/v1/sessions/{sid_3}/messages?user=user-1", headers=auth_a).json()["messages"]) == 2

    # Test I: Legacy full-array client does NOT duplicate already-persisted messages
    leg_sid = "legacy-conv-1"
    l1 = client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={
            "session_id": leg_sid,
            "user": "user-leg",
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "Hi there!"},
                {"role": "user", "content": "count employees"},
            ],
            "stream": False,
        },
    )
    assert l1.status_code == 200
    assert len(client.get(f"/v1/sessions/{leg_sid}/messages?user=user-leg", headers=auth_a).json()["messages"]) == 4
    l2 = client.post(
        "/v1/chat/completions",
        headers=auth_a,
        json={
            "session_id": leg_sid,
            "user": "user-leg",
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "Hi there!"},
                {"role": "user", "content": "count employees"},
                {"role": "assistant", "content": l1.json()["choices"][0]["message"]["content"]},
                {"role": "user", "content": "show employees"},
            ],
            "stream": False,
        },
    )
    assert l2.status_code == 200
    # Only the new turn (2 msgs) was added -> total 6 (NOT 10!)
    assert len(client.get(f"/v1/sessions/{leg_sid}/messages?user=user-leg", headers=auth_a).json()["messages"]) == 6

    # Rename & Delete session
    ren = client.patch(f"/v1/sessions/{sid_1}", headers=auth_a, json={"user": "user-1", "title": "Renamed HR"})
    assert ren.status_code == 200 and ren.json()["title"] == "Renamed HR"
    listed = client.get("/v1/sessions?user=user-1", headers=auth_a).json()["sessions"]
    assert any(s["session_id"] == sid_1 and s["title"] == "Renamed HR" for s in listed)

    # Test G: Full server restart preserves all sessions & messages from control.db
    client_restarted = TestClient(create_app(settings=settings))
    after_restart = client_restarted.get(f"/v1/sessions/{sid_1}/messages?user=user-1", headers=auth_a)
    assert after_restart.status_code == 200
    assert len(after_restart.json()["messages"]) == 4

    # Delete session removes it cleanly
    d_resp = client_restarted.delete(f"/v1/sessions/{sid_3}?user=user-1", headers=auth_a)
    assert d_resp.status_code == 200 and d_resp.json()["deleted"] is True
    assert client_restarted.get(f"/v1/sessions/{sid_3}/messages?user=user-1", headers=auth_a).status_code == 404

    # Test L: Idempotent migration endpoint
    mig_payload = {
        "user": "mig-user",
        "sessions": [
            {
                "session_id": "old-uuid-1",
                "title": "Old MariaDB Chat",
                "messages": [
                    {"external_id": "m1", "role": "user", "content": "hello"},
                    {"external_id": "m2", "role": "assistant", "content": "Hello!"},
                ],
            }
        ],
    }
    imp1 = client_restarted.post(f"/api/v1/projects/{pid_a}/sessions/import", headers=adm, json=mig_payload).json()
    assert imp1["imported_sessions"] == 1
    assert imp1["imported_messages"] == 2
    imp2 = client_restarted.post(f"/api/v1/projects/{pid_a}/sessions/import", headers=adm, json=mig_payload).json()
    assert imp2["imported_sessions"] == 0
    assert imp2["imported_messages"] == 0
    assert imp2["skipped_messages"] == 2
    mig_msgs = client_restarted.get("/v1/sessions/old-uuid-1/messages?user=mig-user", headers=auth_a).json()
    assert len(mig_msgs["messages"]) == 2
    assert mig_msgs["title"] == "Old MariaDB Chat"


def test_signed_hmac_sessions_block_spoofed_user_query(tmp_path: Path) -> None:
    db_a = _make_db(tmp_path / "hmac.db", "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT);")
    settings = _make_settings(tmp_path)
    client = TestClient(create_app(settings=settings))
    pid, key = _setup_project(client, {}, "HMAC Chat", db_a, "items")
    client.patch(f"/api/v1/projects/{pid}", json={"trust_mode": "signed_hmac", "user_signing_secret": "sec_123"})

    def _hdrs(uid: str, nonce: str) -> dict[str, str]:
        import time

        ts = int(time.time())
        sig = sign_user_assertion("sec_123", user_id=uid, role="", timestamp=ts, nonce=nonce)
        return {
            "Authorization": f"Bearer {key}",
            "X-RAD-User-Id": uid,
            "X-RAD-User-Timestamp": str(ts),
            "X-RAD-User-Nonce": nonce,
            "X-RAD-User-Signature": sig,
        }

    # Alice creates a session
    c = client.post("/v1/sessions", headers=_hdrs("alice", "n1"), json={"title": "Alice Private"})
    assert c.status_code == 201
    sid = c.json()["session_id"]

    # Bob tries spoofing ?user=alice — must still only see Bob's empty namespace -> 404!
    spoof = client.get(f"/v1/sessions/{sid}/messages?user=alice", headers=_hdrs("bob", "n2"))
    assert spoof.status_code == 404
    # Alice accesses her own session -> 200
    ok = client.get(f"/v1/sessions/{sid}/messages", headers=_hdrs("alice", "n3"))
    assert ok.status_code == 200 and ok.json()["title"] == "Alice Private"
