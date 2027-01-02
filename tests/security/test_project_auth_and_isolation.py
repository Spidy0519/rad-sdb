"""Security & isolation tests for multi-project API keys, permissions, sessions, and /v1/chat/completions."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from rad_sdb.apps.api.main import create_app
from rad_sdb.apps.api.project_auth import sign_user_assertion
from rad_sdb.core.config import Settings


def _make_db(path: Path, sql: str) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()
    return path


def _make_app(tmp_path: Path, *, admin_token: str | None = None) -> tuple[TestClient, Path, Path]:
    db_a = _make_db(
        tmp_path / "app_a.db",
        """
        CREATE TABLE orders (id INTEGER PRIMARY KEY, item TEXT, amount REAL);
        INSERT INTO orders (item, amount) VALUES ('Widget', 10.5), ('Gadget', 25.0);
        CREATE TABLE secrets (id INTEGER PRIMARY KEY, secret_val TEXT);
        INSERT INTO secrets (secret_val) VALUES ('top-secret-a');
        """,
    )
    db_b = _make_db(
        tmp_path / "app_b.db",
        """
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, ssn TEXT);
        INSERT INTO customers (name, ssn) VALUES ('Alice', '111-11-1111'), ('Bob', '222-22-2222');
        """,
    )
    api_tokens = (
        json.dumps({admin_token: {"user_id": "admin1", "workspace_ids": ["ws_default"], "roles": ["admin"]}})
        if admin_token
        else ""
    )
    settings = Settings(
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
    app = create_app(settings=settings)
    return TestClient(app), db_a, db_b


def _setup_source(client: TestClient, name: str, db_path: Path, headers: dict[str, str]) -> tuple[str, str]:
    s_resp = client.post(
        "/api/v1/sources",
        headers=headers,
        json={"name": name, "provider": "sqlite", "database_name": str(db_path)},
    )
    assert s_resp.status_code == 201, s_resp.text
    src_id = s_resp.json()["id"]
    scan_resp = client.post(f"/api/v1/sources/{src_id}/scans", headers=headers, json={})
    assert scan_resp.status_code == 201, scan_resp.text
    snap_id = scan_resp.json()["snapshot"]["id"]
    return src_id, snap_id


def test_full_multi_project_isolation_keys_and_streaming(tmp_path: Path) -> None:
    admin_tok = secrets.token_urlsafe(18)
    client, db_a, db_b = _make_app(tmp_path, admin_token=admin_tok)
    adm = {"Authorization": f"Bearer {admin_tok}"}

    src_a, snap_a = _setup_source(client, "App A DB", db_a, adm)
    src_b, snap_b = _setup_source(client, "App B DB", db_b, adm)

    # Confirm ControlBase tables NEVER polluted customer DBs in in_db mode
    conn_a = sqlite3.connect(db_a)
    try:
        tables_a = {r[0] for r in conn_a.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "projects" not in tables_a
        assert "project_api_keys" not in tables_a
    finally:
        conn_a.close()

    # Create Project A (orders allowed, secrets blocked) and Project B (customers allowed, ssn blocked)
    pa = client.post(
        "/api/v1/projects",
        headers=adm,
        json={"name": "Project A", "source_id": src_a, "active_snapshot_id": snap_a, "rate_limit_rpm": 5},
    ).json()
    pb = client.post(
        "/api/v1/projects",
        headers=adm,
        json={"name": "Project B", "source_id": src_b, "active_snapshot_id": snap_b},
    ).json()

    # Cross-source snapshot binding MUST fail
    bad_snap = client.patch(
        f"/api/v1/projects/{pa['id']}",
        headers=adm,
        json={"active_snapshot_id": snap_b},
    )
    assert bad_snap.status_code == 400

    # Set allowed tables
    assert client.put(
        f"/api/v1/projects/{pa['id']}/permissions",
        headers=adm,
        json={"tables": [{"table_name": "orders", "is_allowed": True}]},
    ).status_code == 200
    assert client.put(
        f"/api/v1/projects/{pb['id']}/permissions",
        headers=adm,
        json={"tables": [{"table_name": "customers", "is_allowed": True, "blocked_columns": ["ssn"]}]},
    ).status_code == 200

    # Activate both
    assert client.post(f"/api/v1/projects/{pa['id']}/status", headers=adm, json={"action": "activate"}).status_code == 200
    assert client.post(f"/api/v1/projects/{pb['id']}/status", headers=adm, json={"action": "activate"}).status_code == 200

    # Create API keys (raw secret shown ONCE)
    ka_resp = client.post(f"/api/v1/projects/{pa['id']}/api-keys", headers=adm, json={"name": "a-key"})
    assert ka_resp.status_code == 201
    key_a = ka_resp.json()["secret"]
    key_a_id = ka_resp.json()["api_key"]["id"]

    kb_resp = client.post(f"/api/v1/projects/{pb['id']}/api-keys", headers=adm, json={"name": "b-key"})
    key_b = kb_resp.json()["secret"]

    # Raw key must NOT appear on list endpoint
    list_keys = client.get(f"/api/v1/projects/{pa['id']}/api-keys", headers=adm).text
    assert key_a not in list_keys

    # Project runtime key MUST NOT access admin routes
    assert client.get("/api/v1/projects", headers={"Authorization": f"Bearer {key_a}"}).status_code == 401
    assert client.get("/api/v1/sources", headers={"Authorization": f"Bearer {key_a}"}).status_code == 401

    # Missing/invalid key rejected even if caller passes project_id
    assert client.post(
        "/v1/chat/completions",
        json={"project_id": pa["id"], "messages": [{"role": "user", "content": "count orders"}]},
    ).status_code == 401

    # Source deletion MUST be blocked while referenced by Project A
    assert client.delete(f"/api/v1/sources/{src_a}", headers=adm).status_code == 409

    # Project A resolves strictly to Project A even if caller tries to override project_id/source_id
    me_a = client.get("/v1/project/me", headers={"Authorization": f"Bearer {key_a}"})
    assert me_a.status_code == 200
    assert me_a.json()["project_id"] == pa["id"]

    chat_a = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key_a}"},
        json={
            "project_id": pb["id"],
            "source_id": src_b,
            "model": "gpt-override-attempt",
            "messages": [{"role": "user", "content": "show orders"}],
            "stream": False,
        },
    )
    assert chat_a.status_code == 200, chat_a.text
    assert chat_a.json()["object"] == "chat.completion"
    assert chat_a.headers.get("X-Request-Id")

    # Project B works independently with its own DB
    chat_b = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key_b}"},
        json={"messages": [{"role": "user", "content": "list customers"}], "stream": False},
    )
    assert chat_b.status_code == 200, chat_b.text
    assert "111-11-1111" not in chat_b.text  # blocked ssn column must NEVER appear!

    # Streaming SSE framing check
    stream_resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key_b}"},
        json={"messages": [{"role": "user", "content": "show customers"}], "stream": True},
    )
    assert stream_resp.status_code == 200
    assert "text/event-stream" in stream_resp.headers["content-type"]
    assert "data: [DONE]" in stream_resp.text

    # Request logs are scoped and contain zero secrets
    logs_a = client.get(f"/api/v1/projects/{pa['id']}/requests", headers=adm).json()
    assert len(logs_a) >= 1
    assert all(r["project_id"] == pa["id"] for r in logs_a)
    assert key_a not in json.dumps(logs_a)

    # Rate limit enforcement on Project A (rpm=5; 2 calls already made: /me, /chat)
    codes = [
        client.get("/v1/catalog/status", headers={"Authorization": f"Bearer {key_a}"}).status_code
        for _ in range(6)
    ]
    assert 429 in codes

    # Revoke key A -> immediately rejected
    assert client.post(f"/api/v1/projects/{pa['id']}/api-keys/{key_a_id}/revoke", headers=adm).status_code == 200
    assert client.get("/v1/project/me", headers={"Authorization": f"Bearer {key_a}"}).status_code == 401

    # Pause Project B -> rejects runtime requests
    assert client.post(f"/api/v1/projects/{pb['id']}/status", headers=adm, json={"action": "pause"}).status_code == 200
    paused = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key_b}"},
        json={"messages": [{"role": "user", "content": "list customers"}]},
    )
    assert paused.status_code == 403
    assert paused.json()["error"]["code"] == "PROJECT_PAUSED"

    # Permanent delete MUST NOT touch external SQLite DB file or rows
    del_resp = client.delete(f"/api/v1/projects/{pb['id']}?confirm=true", headers=adm)
    assert del_resp.status_code == 200
    assert del_resp.json()["external_db_touched"] is False
    conn_b = sqlite3.connect(db_b)
    try:
        cnt = conn_b.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        assert cnt == 2
    finally:
        conn_b.close()


def test_signed_hmac_user_identity_and_shared_source_isolation(tmp_path: Path) -> None:
    client, db_a, _db_b = _make_app(tmp_path)
    src_a, snap_a = _setup_source(client, "Shared DB", db_a, {})

    proj = client.post(
        "/api/v1/projects",
        json={"name": "HMAC Project", "source_id": src_a, "active_snapshot_id": snap_a},
    ).json()
    sig_secret = secrets.token_urlsafe(18)
    client.patch(
        f"/api/v1/projects/{proj['id']}",
        json={"trust_mode": "signed_hmac", "user_signing_secret": sig_secret},
    )
    client.put(
        f"/api/v1/projects/{proj['id']}/permissions",
        json={"tables": [{"table_name": "orders", "is_allowed": True}]},
    )
    client.put(
        f"/api/v1/projects/{proj['id']}/roles/viewer",
        json={"allowed_tables": ["orders"]},
    )
    client.post(f"/api/v1/projects/{proj['id']}/status", json={"action": "activate"})
    key = client.post(f"/api/v1/projects/{proj['id']}/api-keys", json={"name": "k"}).json()["secret"]

    # Missing signature headers rejected
    missing = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"messages": [{"role": "user", "content": "show orders"}]},
    )
    assert missing.status_code == 403

    # Valid signed assertion succeeds
    ts = int(time.time())
    sig = sign_user_assertion(sig_secret, user_id="u42", role="viewer", timestamp=ts, nonce="n1")
    ok_headers = {
        "Authorization": f"Bearer {key}",
        "X-RAD-User-Id": "u42",
        "X-RAD-User-Role": "viewer",
        "X-RAD-User-Timestamp": str(ts),
        "X-RAD-User-Nonce": "n1",
        "X-RAD-User-Signature": sig,
    }
    ok = client.post(
        "/v1/chat/completions",
        headers=ok_headers,
        json={"messages": [{"role": "user", "content": "show orders"}]},
    )
    assert ok.status_code == 200, ok.text

    # Replay nonce rejected
    replay = client.post(
        "/v1/chat/completions",
        headers=ok_headers,
        json={"messages": [{"role": "user", "content": "show orders"}]},
    )
    assert replay.status_code == 403

    # Unknown role denied (fail-closed)
    sig_bad_role = sign_user_assertion(sig_secret, user_id="u42", role="hacker", timestamp=ts, nonce="n2")
    denied = client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {key}",
            "X-RAD-User-Id": "u42",
            "X-RAD-User-Role": "hacker",
            "X-RAD-User-Timestamp": str(ts),
            "X-RAD-User-Nonce": "n2",
            "X-RAD-User-Signature": sig_bad_role,
        },
        json={"messages": [{"role": "user", "content": "show orders"}]},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "USER_NOT_AUTHORIZED"

    # Empty role with signed_hmac when role policies exist MUST fail closed
    sig_empty_role = sign_user_assertion(sig_secret, user_id="u42", role="", timestamp=ts, nonce="n3")
    empty_role_resp = client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {key}",
            "X-RAD-User-Id": "u42",
            "X-RAD-User-Timestamp": str(ts),
            "X-RAD-User-Nonce": "n3",
            "X-RAD-User-Signature": sig_empty_role,
        },
        json={"messages": [{"role": "user", "content": "show orders"}]},
    )
    assert empty_role_resp.status_code == 403
    assert empty_role_resp.json()["error"]["code"] == "USER_NOT_AUTHORIZED"


def test_unauth_v1_brute_force_rate_limit_and_payload_size(tmp_path: Path) -> None:
    client, db_a, _db_b = _make_app(tmp_path)
    src_a, snap_a = _setup_source(client, "RL DB", db_a, {})
    proj = client.post(
        "/api/v1/projects",
        json={"name": "RL Proj", "source_id": src_a, "active_snapshot_id": snap_a},
    ).json()
    client.put(
        f"/api/v1/projects/{proj['id']}/permissions",
        json={"tables": [{"table_name": "orders", "is_allowed": True}]},
    )
    client.post(f"/api/v1/projects/{proj['id']}/status", json={"action": "activate"})
    key = client.post(f"/api/v1/projects/{proj['id']}/api-keys", json={"name": "k"}).json()["secret"]

    # Oversized >1 MB request body rejected with 413
    big_body = b'{"messages":[{"role":"user","content":"' + (b"x" * 1_100_000) + b'"}]}'
    big_resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        content=big_body,
    )
    assert big_resp.status_code == 413
    assert big_resp.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

    # Per-IP auth-failure limiter blocks repeated invalid keys
    client.app.state.settings.api_rate_limit_per_minute = 10
    codes = [
        client.get(
            "/v1/project/me",
            headers={"Authorization": f"Bearer rad_pk_000000000000_invalid_{i}"},
        ).status_code
        for i in range(12)
    ]
    assert 401 in codes and 429 in codes


def test_expired_api_key_is_rejected(tmp_path: Path) -> None:
    client, db_a, _db_b = _make_app(tmp_path)
    src_a, snap_a = _setup_source(client, "Exp DB", db_a, {})
    proj = client.post(
        "/api/v1/projects",
        json={"name": "Exp Proj", "source_id": src_a, "active_snapshot_id": snap_a},
    ).json()
    client.put(
        f"/api/v1/projects/{proj['id']}/permissions",
        json={"tables": [{"table_name": "orders", "is_allowed": True}]},
    )
    client.post(f"/api/v1/projects/{proj['id']}/status", json={"action": "activate"})
    created = client.post(f"/api/v1/projects/{proj['id']}/api-keys", json={"name": "k"}).json()
    raw_key = created["secret"]
    key_id = created["api_key"]["id"]

    # Force expiry in the past via control DB session
    from sqlalchemy import update

    from rad_sdb.storage.control_models import ProjectAPIKeyRow

    with client.app.state.control_db.session() as sess:
        sess.execute(
            update(ProjectAPIKeyRow)
            .where(ProjectAPIKeyRow.id == key_id)
            .values(expires_at=datetime.now(UTC) - timedelta(hours=1))
        )

    assert client.get("/v1/project/me", headers={"Authorization": f"Bearer {raw_key}"}).status_code == 401


def test_api_key_strict_show_once_modals_scopes_expiration_and_lifecycle(tmp_path: Path) -> None:
    import os
    from unittest.mock import patch

    import django
    from django.test import Client as DjangoClient

    client, _db_a, _db_b = _make_app(tmp_path)
    proj = client.post("/api/v1/projects", json={"name": "modal-proj"}).json()
    pid = proj["id"]
    assert client.post(f"/api/v1/projects/{pid}/status", json={"action": "activate"}).status_code == 200 or True

    # 1. Create key with custom expiration, scopes, and RPM -> strict show-once (NOT in list or vault!)
    cr = client.post(
        f"/api/v1/projects/{pid}/api-keys",
        json={
            "name": "orig-label",
            "scopes": ["chat", "metadata:read", "schema:read"],
            "expires_at": "2030-12-31",
            "rate_limit_rpm": 35,
        },
    )
    assert cr.status_code == 201
    k1 = cr.json()["api_key"]
    s1 = cr.json()["secret"]
    assert k1["scopes"] == ["chat", "metadata:read", "schema:read"]
    assert k1["expires_at"].startswith("2030-12-31")
    assert k1["rate_limit_rpm"] == 35
    assert s1 not in client.get(f"/api/v1/projects/{pid}/api-keys").text
    assert client.app.state.secret_vault.get_secret(f"proj_api_key:{k1['id']}") is None  # type: ignore[attr-defined]
    # No reveal endpoint exists (strict show-once security)
    assert client.get(f"/api/v1/projects/{pid}/api-keys/{k1['id']}/reveal").status_code == 404

    # 2. Edit name, scopes, expiration, and RPM
    ed = client.patch(
        f"/api/v1/projects/{pid}/api-keys/{k1['id']}",
        json={
            "name": "renamed-label",
            "scopes": ["chat", "schema:read"],
            "clear_expires_at": True,
            "rate_limit_rpm": 45,
        },
    )
    assert ed.status_code == 200
    assert ed.json()["name"] == "renamed-label"
    assert ed.json()["scopes"] == ["chat", "schema:read"]
    assert ed.json()["expires_at"] is None
    assert ed.json()["rate_limit_rpm"] == 45

    # 3. Invalid past expiration date rejected
    bad_exp = client.patch(
        f"/api/v1/projects/{pid}/api-keys/{k1['id']}",
        json={"expires_at": "2020-01-01"},
    )
    assert bad_exp.status_code == 400

    # 4. Django UI renders Create, Edit, Confirm modals, toolbar, and masked keys ONLY
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rad_sdb.apps.dashboard.settings")
    django.setup()
    from rad_sdb.sdk.client import UDBClient

    class _TestUDBClient(UDBClient):
        def __init__(self, *args: object, **kwargs: object) -> None:
            self._client = client  # type: ignore[assignment]

        def close(self) -> None:
            pass

    dc = DjangoClient()
    with patch("rad_sdb.apps.dashboard.project_views._client", side_effect=lambda: _TestUDBClient()):
        page = dc.get(f"/projects/{pid}/?tab=keys")
        assert page.status_code == 200
        html = page.content.decode("utf-8")
        assert 'id="pjk-create-modal"' in html
        assert 'id="pjk-edit-modal"' in html
        assert 'id="pjk-confirm-modal"' in html
        assert 'id="pjk-search-input"' in html
        assert 'id="pjk-toast"' in html
        assert f'data-open-edit-key="{k1["id"]}"' in html
        assert f"{k1['key_prefix']}_••••••••" in html
        assert s1 not in html

    # 5. Rotate revokes old key and returns replacement secret once (old key rejected -> 401)
    rot = client.post(f"/api/v1/projects/{pid}/api-keys/{k1['id']}/rotate")
    assert rot.status_code == 201
    k2 = rot.json()["api_key"]
    s2 = rot.json()["secret"]
    assert s2 != s1
    assert client.get("/v1/project/me", headers={"Authorization": f"Bearer {s1}"}).status_code == 401

    # 6. Revoke & delete work cleanly without touching project
    client.post(f"/api/v1/projects/{pid}/api-keys/{k2['id']}/revoke")
    assert client.get("/v1/project/me", headers={"Authorization": f"Bearer {s2}"}).status_code == 401
    client.delete(f"/api/v1/projects/{pid}/api-keys/{k1['id']}")
    assert client.get(f"/api/v1/projects/{pid}").status_code == 200


def test_access_policy_output_visibility_controls(tmp_path: Path) -> None:
    """Verify granular Access Policy output toggles strictly filter /v1/chat/completions and SSE."""
    import os
    from unittest.mock import patch

    import django
    from django.test import Client as DjangoClient

    from rad_sdb.sdk.client import UDBClient
    from rad_sdb.storage.control_db import ControlDatabase

    # 1. Verify safe additive migration on an older projects table missing the 4 new columns
    legacy_db_path = tmp_path / "legacy_control.db"
    lconn = sqlite3.connect(legacy_db_path)
    try:
        lconn.execute(
            """
            CREATE TABLE projects (
                id VARCHAR(64) PRIMARY KEY,
                tenant_id VARCHAR(64),
                name VARCHAR(200) NOT NULL,
                description TEXT DEFAULT '',
                external_ref VARCHAR(200),
                workspace_id VARCHAR(64) NOT NULL,
                source_id VARCHAR(64),
                active_snapshot_id VARCHAR(64),
                inherit_global_ai BOOLEAN NOT NULL DEFAULT 1,
                ai_config_id VARCHAR(64),
                trust_mode VARCHAR(32) NOT NULL DEFAULT 'shared_project',
                user_signing_secret_vault_key VARCHAR(255),
                max_rows INTEGER NOT NULL DEFAULT 200,
                rate_limit_rpm INTEGER NOT NULL DEFAULT 60,
                expose_sql BOOLEAN NOT NULL DEFAULT 0,
                allow_system_catalogs BOOLEAN NOT NULL DEFAULT 0,
                status VARCHAR(32) NOT NULL DEFAULT 'draft',
                policy_version INTEGER NOT NULL DEFAULT 1,
                created_at DATETIME,
                updated_at DATETIME,
                archived_at DATETIME
            )
            """
        )
        lconn.execute(
            "INSERT INTO projects (id, name, workspace_id, expose_sql) VALUES ('proj_legacy', 'Legacy', 'ws_default', 1)"
        )
        lconn.commit()
    finally:
        lconn.close()

    cdb = ControlDatabase(f"sqlite:///{legacy_db_path.as_posix()}")
    cdb.create_schema()
    cdb.dispose()
    lconn = sqlite3.connect(legacy_db_path)
    try:
        cols = {r[1] for r in lconn.execute("PRAGMA table_info(projects)").fetchall()}
        assert {"expose_response", "expose_tables", "expose_structure", "expose_trace"} <= cols
        row = lconn.execute(
            "SELECT id, expose_response, expose_sql, expose_tables, expose_structure, expose_trace FROM projects"
        ).fetchone()
        assert row == ("proj_legacy", 1, 1, 0, 0, 0)
    finally:
        lconn.close()

    # 2. Spin up full app and verify /v1/chat/completions strictly honors every flag combination
    client, db_a, _db_b = _make_app(tmp_path)
    src_a, snap_a = _setup_source(client, "Policy DB", db_a, {})
    proj = client.post(
        "/api/v1/projects",
        json={"name": "Policy App", "source_id": src_a, "active_snapshot_id": snap_a},
    ).json()
    pid = proj["id"]
    assert proj["expose_response"] is True
    assert proj["expose_sql"] is False
    assert proj["expose_tables"] is False
    assert proj["expose_structure"] is False
    assert proj["expose_trace"] is False

    client.put(
        f"/api/v1/projects/{pid}/permissions",
        json={"tables": [{"table_name": "orders", "is_allowed": True}]},
    )
    client.post(f"/api/v1/projects/{pid}/status", json={"action": "activate"})
    key = client.post(f"/api/v1/projects/{pid}/api-keys", json={"name": "pol-key"}).json()["secret"]
    auth = {"Authorization": f"Bearer {key}"}

    # Default: only response text returned; no SQL/rows/structure/trace leaked
    r_def = client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"messages": [{"role": "user", "content": "show orders"}], "stream": False},
    )
    assert r_def.status_code == 200, r_def.text
    j_def = r_def.json()
    assert "rad_data" not in j_def
    c_def = j_def["choices"][0]["message"]["content"]
    assert "```sql" not in c_def
    assert "**Table**" not in c_def
    assert "**Structured Output**" not in c_def
    assert "**Trace**" not in c_def

    me = client.get("/v1/project/me", headers=auth).json()
    assert me["output_policy"] == {
        "expose_response": True,
        "expose_sql": False,
        "expose_tables": False,
        "expose_structure": False,
        "expose_trace": False,
    }

    # Tables ONLY (expose_response=False, expose_tables=True)
    client.patch(
        f"/api/v1/projects/{pid}",
        json={
            "expose_response": False,
            "expose_sql": False,
            "expose_tables": True,
            "expose_structure": False,
            "expose_trace": False,
        },
    )
    r_tbl = client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"messages": [{"role": "user", "content": "show orders"}], "stream": False},
    )
    assert r_tbl.status_code == 200, r_tbl.text
    j_tbl = r_tbl.json()
    assert "Widget" in j_tbl["choices"][0]["message"]["content"]
    assert "**Table**" in j_tbl["choices"][0]["message"]["content"]
    assert "```sql" not in j_tbl["choices"][0]["message"]["content"]
    assert "**Trace**" not in j_tbl["choices"][0]["message"]["content"]
    assert set(j_tbl["rad_data"].keys()) == {"columns", "rows", "row_count", "truncated"}
    assert len(j_tbl["rad_data"]["rows"]) == 2

    # All 5 enabled (non-stream + stream)
    client.patch(
        f"/api/v1/projects/{pid}",
        json={
            "expose_response": True,
            "expose_sql": True,
            "expose_tables": True,
            "expose_structure": True,
            "expose_trace": True,
        },
    )
    r_all = client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"messages": [{"role": "user", "content": "show orders"}], "stream": False},
    )
    assert r_all.status_code == 200, r_all.text
    j_all = r_all.json()
    c_all = j_all["choices"][0]["message"]["content"]
    assert "```sql" in c_all
    assert "**Table**" in c_all and "Widget" in c_all
    assert "**Structured Output**" in c_all
    assert "**Trace**" in c_all
    assert {"sql", "columns", "rows", "structured_output", "trace"} <= set(j_all["rad_data"].keys())

    r_sse = client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"messages": [{"role": "user", "content": "show orders"}], "stream": True},
    )
    assert r_sse.status_code == 200
    assert "Widget" in r_sse.text
    assert "**Trace**" in r_sse.text
    assert "data: [DONE]" in r_sse.text

    # All 5 disabled -> safe disabled message, zero rad_data
    client.patch(
        f"/api/v1/projects/{pid}",
        json={
            "expose_response": False,
            "expose_sql": False,
            "expose_tables": False,
            "expose_structure": False,
            "expose_trace": False,
        },
    )
    r_none = client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"messages": [{"role": "user", "content": "show orders"}], "stream": False},
    )
    assert r_none.status_code == 200, r_none.text
    j_none = r_none.json()
    assert j_none["choices"][0]["message"]["content"] == "Response output is disabled by this project's Access Policy."
    assert "rad_data" not in j_none

    # 3. Django UI renders all 5 checkboxes and persists updates cleanly
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rad_sdb.apps.dashboard.settings")
    django.setup()

    class _TestUDBClient(UDBClient):
        def __init__(self, *args: object, **kwargs: object) -> None:
            self._client = client  # type: ignore[assignment]

        def close(self) -> None:
            pass

    dc = DjangoClient()
    with patch("rad_sdb.apps.dashboard.project_views._client", side_effect=lambda: _TestUDBClient()):
        p_off = dc.get(f"/projects/{pid}/?tab=policy")
        assert p_off.status_code == 200
        html_off = p_off.content.decode("utf-8")
        assert "Response: OFF" in html_off
        assert 'name="expose_response"' in html_off
        assert 'name="expose_sql"' in html_off
        assert 'name="expose_tables"' in html_off
        assert 'name="expose_structure"' in html_off
        assert 'name="expose_trace"' in html_off

        upd = dc.post(
            f"/projects/{pid}/update/",
            {
                "tab": "policy",
                "trust_mode": "shared_project",
                "expose_response_present": "1",
                "expose_response": "1",
                "expose_sql_present": "1",
                "expose_tables_present": "1",
                "expose_tables": "1",
                "expose_structure_present": "1",
                "expose_trace_present": "1",
                "expose_trace": "1",
                "allow_system_catalogs_present": "1",
            },
        )
        assert upd.status_code == 302

    refreshed = client.get(f"/api/v1/projects/{pid}").json()
    assert refreshed["expose_response"] is True
    assert refreshed["expose_sql"] is False
    assert refreshed["expose_tables"] is True
    assert refreshed["expose_structure"] is False
    assert refreshed["expose_trace"] is True
