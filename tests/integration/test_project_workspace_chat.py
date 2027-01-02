"""Integration tests for Project Workspace multi-turn Live Chat UI, role simulation, and summary KPIs."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from rad_sdb.apps.api.main import create_app
from rad_sdb.core.config import Settings


def test_workspace_chat_role_simulation_sql_gate_and_clear(tmp_path: Path) -> None:
    db_path = tmp_path / "shop.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE orders (id INTEGER PRIMARY KEY, item TEXT, total REAL);
        INSERT INTO orders (item, total) VALUES ('Laptop', 999.0), ('Mouse', 25.0);
        CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, password_hash TEXT);
        INSERT INTO users (name, password_hash) VALUES ('Alice', 'hash_secret_1');
        """
    )
    conn.commit()
    conn.close()

    settings = Settings(
        environment="test",
        storage_mode="in_db",
        connections_registry_path=str(tmp_path / "connections.json"),
        control_db_url=f"sqlite:///{(tmp_path / 'control.db').as_posix()}",
        secret_files_dir=str(tmp_path / "secrets"),
        ai_config_path=str(tmp_path / "ai.json"),
        ai_env_path=None,
        allow_local_no_auth=True,
        prefer_os_keyring=False,
        auto_detect_schema_drift=False,
    )
    client = TestClient(create_app(settings=settings))

    src_id = client.post(
        "/api/v1/sources",
        json={"name": "Shop DB", "provider": "sqlite", "database_name": str(db_path)},
    ).json()["id"]
    snap_id = client.post(f"/api/v1/sources/{src_id}/scans", json={}).json()["snapshot"]["id"]
    proj = client.post(
        "/api/v1/projects",
        json={"name": "Shop Assistant", "source_id": src_id, "active_snapshot_id": snap_id},
    ).json()
    pid = proj["id"]

    # Configure orders + users (with blocked password_hash)
    client.put(
        f"/api/v1/projects/{pid}/permissions",
        json={
            "tables": [
                {"table_name": "orders", "is_allowed": True},
                {"table_name": "users", "is_allowed": True, "blocked_columns": ["password_hash"]},
            ]
        },
    )
    client.put(
        f"/api/v1/projects/{pid}/roles/viewer",
        json={"allowed_tables": ["orders"], "max_rows": 1},
    )
    client.post(f"/api/v1/projects/{pid}/status", json={"action": "activate"})
    key = client.post(f"/api/v1/projects/{pid}/api-keys", json={"name": "k"}).json()["secret"]

    # 1. Projects summary endpoint works and exposes non-secret KPIs
    summary = client.get("/api/v1/projects/summary")
    assert summary.status_code == 200
    assert summary.json()["total_projects"] == 1
    assert summary.json()["ready_projects"] == 1
    assert summary.json()["active_keys_total"] == 1

    # 2. Admin chat with expose_sql=False hides sql_preview & omits blocked columns
    r1 = client.post(
        f"/api/v1/projects/{pid}/test-chat",
        json={"question": "show users"},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["ok"] is True
    assert d1["sql_preview"] is None
    assert "hash_secret_1" not in json.dumps(d1)
    assert "password_hash" not in d1["columns"]

    # 3. Enable expose_sql -> sql_preview returned
    client.patch(f"/api/v1/projects/{pid}", json={"expose_sql": True})
    r2 = client.post(
        f"/api/v1/projects/{pid}/test-chat",
        json={"question": "show orders"},
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["ok"] is True
    assert d2["sql_preview"] and "orders" in d2["sql_preview"].lower()

    # 4. Simulate restricted role 'viewer' (only orders, max_rows=1)
    r_role = client.post(
        f"/api/v1/projects/{pid}/test-chat",
        json={"question": "show orders", "simulate_role": "viewer"},
    )
    assert r_role.status_code == 200
    assert len(r_role.json()["rows"]) == 1

    # 5. Customer session survives clearing admin test-chat history
    cust_resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"session_id": "cust_sess_1", "messages": [{"role": "user", "content": "show orders"}]},
    )
    assert cust_resp.status_code == 200
    clr = client.delete(f"/api/v1/projects/{pid}/test-chat/history")
    assert clr.status_code == 200
    assert clr.json()["cleared"] is True

    # Customer session still exists in the authoritative store (source DB in in_db mode)
    cust_hist = client.get(
        "/v1/sessions/cust_sess_1/messages",
        headers={"Authorization": f"Bearer {key}"},
    )
    assert cust_hist.status_code == 200
    assert len(cust_hist.json()["messages"]) == 2

    # 6. Integration overview returns endpoints, error_codes, and filters cleanly
    ov = client.get(f"/api/v1/integrations/overview?project_id={pid}&status_code=200")
    assert ov.status_code == 200
    ov_data = ov.json()
    assert len(ov_data["endpoints"]) >= 4
    assert len(ov_data["error_codes"]) >= 8
    assert key not in json.dumps(ov_data)

    # 7. Diagnostic endpoint with sample question works end-to-end
    diag = client.post(
        f"/api/v1/integrations/{pid}/test-public-api",
        json={"question": "show orders"},
    )
    assert diag.status_code == 200
    assert diag.json()["overall_ready"] is True
    assert diag.json()["sample_result"]["ok"] is True

    # 8. API key Rename/Edit (PATCH) keeps auth working & updates metadata
    key_id = client.get(f"/api/v1/projects/{pid}/api-keys").json()[0]["id"]
    upd = client.patch(
        f"/api/v1/projects/{pid}/api-keys/{key_id}",
        json={"name": "erp-prod-renamed", "rate_limit_rpm": 120},
    )
    assert upd.status_code == 200
    assert upd.json()["name"] == "erp-prod-renamed"
    assert upd.json()["rate_limit_rpm"] == 120
    assert client.get("/v1/project/me", headers={"Authorization": f"Bearer {key}"}).status_code == 200

    # Cross-project key edit/delete fails with 404
    other_proj = client.post("/api/v1/projects", json={"name": "Other"}).json()["id"]
    assert client.patch(f"/api/v1/projects/{other_proj}/api-keys/{key_id}", json={"name": "hijack"}).status_code == 404
    assert client.delete(f"/api/v1/projects/{other_proj}/api-keys/{key_id}").status_code == 404

    # 9. Delete API key permanently removes record & immediately rejects runtime use
    del_k = client.delete(f"/api/v1/projects/{pid}/api-keys/{key_id}")
    assert del_k.status_code == 200
    assert del_k.json()["deleted"] is True
    assert client.get("/v1/project/me", headers={"Authorization": f"Bearer {key}"}).status_code == 401

    # 10. Project AI models endpoint returns preset models cleanly
    mods = client.post(f"/api/v1/projects/{pid}/ai-config/models", json={"provider": "builtin"})
    assert mods.status_code == 200
    assert len(mods.json()["models"]) >= 1

    # 11. Workspace chat returns telemetry fields and respects max_rows override
    tel = client.post(
        f"/api/v1/projects/{pid}/test-chat",
        json={"question": "show orders", "max_rows": 1, "max_context_tables": 4},
    )
    assert tel.status_code == 200
    tjson = tel.json()
    assert len(tjson["rows"]) == 1
    assert "input_tokens" in tjson
    assert "tokens_saved_pct" in tjson
    assert "structured_output" in tjson
