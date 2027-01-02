"""Comprehensive QA & security regression suite covering every Project/Integration button,
form POST, AJAX proxy, API route, SSRF/XSS/IDOR hardening, and existing dashboard tabs.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import django
from django.test import Client as DjangoClient
from fastapi.testclient import TestClient

from rad_sdb.apps.api.main import create_app
from rad_sdb.core.config import Settings
from rad_sdb.sdk.client import UDBClient


def _build_env(tmp_path: Path) -> tuple[TestClient, DjangoClient, str, str, Path]:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rad_sdb.apps.dashboard.settings")
    django.setup()

    db_path = tmp_path / "qa.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, item TEXT, amount REAL, secret_col TEXT)")
    conn.execute("INSERT INTO orders (item, amount, secret_col) VALUES ('Desk', 199.0, 'S1'), ('Chair', 89.0, 'S2')")
    conn.execute("CREATE TABLE audit_private (id INTEGER PRIMARY KEY, note TEXT)")
    conn.execute("INSERT INTO audit_private (note) VALUES ('internal')")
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
    app = create_app(settings=settings)
    api = TestClient(app)

    src_id = api.post(
        "/api/v1/sources",
        json={"name": "QA SQLite", "provider": "sqlite", "database_name": str(db_path)},
    ).json()["id"]
    snap_id = api.post(f"/api/v1/sources/{src_id}/scans", json={}).json()["snapshot"]["id"]
    return api, DjangoClient(), src_id, snap_id, db_path


def test_every_dashboard_route_button_form_and_security_fix(tmp_path: Path) -> None:
    api, dc, src_id, snap_id, db_path = _build_env(tmp_path)

    class _TestUDBClient(UDBClient):
        def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            self._client = api

        def close(self) -> None:
            pass

    with (
        patch("rad_sdb.apps.dashboard.views._client", lambda: _TestUDBClient()),
        patch("rad_sdb.apps.dashboard.project_views._client", lambda: _TestUDBClient()),
    ):
        # 1. All existing dashboard tabs remain healthy (no regressions)
        for path in (
            "/",
            "/connections/",
            "/models/",
            "/review/",
            "/overview/",
            "/runs/",
            "/chat/",
            "/ai/",
            "/mcp/",
            "/settings/",
        ):
            resp = dc.get(path)
            assert resp.status_code == 200, f"Existing tab {path} returned {resp.status_code}"
            if path == "/chat/":
                assert b"btn-header-new-chat" in resp.content
                assert b"<textarea id=\"chat-input\"" in resp.content
                assert b"cui-status-pill" in resp.content

        # 2. Create project via /projects/new/ POST button
        r_create = dc.post(
            "/projects/new/",
            {
                "name": "QA Workspace",
                "description": "End-to-end test project",
                "external_ref": "qa-app",
                "source_id": src_id,
                "trust_mode": "shared_project",
                "inherit_global_ai": "1",
            },
        )
        assert r_create.status_code == 302
        proj_id = r_create.url.split("/projects/")[1].split("/")[0]

        # 3. Overview Save Settings + tab allowlist sanitization (blocks query injection)
        r_upd = dc.post(
            f"/projects/{proj_id}/update/",
            {
                "tab": "overview&err=spoofed",
                "name": "QA Workspace Updated",
                "description": "Updated",
                "external_ref": "qa-app-v2",
                "max_rows": "100",
                "rate_limit_rpm": "30",
            },
        )
        assert r_upd.status_code == 302
        assert "err=spoofed" not in r_upd.url
        assert "tab=overview&msg=" in r_upd.url
        assert r_upd.url.count("?") == 1

        # Bad numeric input -> friendly redirect, NEVER 500
        r_bad_num = dc.post(
            f"/projects/{proj_id}/update/",
            {"tab": "overview", "max_rows": "not-a-number"},
        )
        assert r_bad_num.status_code == 302
        assert "err=" in r_bad_num.url

        # 4. Catalog bind snapshot + refresh scan + permissions save
        r_bind = dc.post(
            f"/projects/{proj_id}/update/",
            {"tab": "catalog", "source_id": src_id, "active_snapshot_id": snap_id},
        )
        assert r_bind.status_code == 302
        r_scan = dc.post(f"/projects/{proj_id}/scan/")
        assert r_scan.status_code == 302

        r_perm = dc.post(
            f"/projects/{proj_id}/permissions/",
            {
                "all_tables": ["orders", "audit_private"],
                "all_schemas": ["", ""],
                "allowed_tables": ["orders"],
                "blocked_orders": "secret_col",
                "blocked_audit_private": "",
            },
        )
        assert r_perm.status_code == 302

        # 5. AI Model tab uses json_script (NO |safe inline script injection!)
        r_ai_page = dc.get(f"/projects/{proj_id}/?tab=ai")
        assert r_ai_page.status_code == 200
        assert b'id="rad-ai-presets-data"' in r_ai_page.content
        assert b"window.__RAD_AI_PRESETS" not in r_ai_page.content

        # AI Model POSTs: switch custom, follow redirect (must use &msg=, NEVER ?tab=ai?msg=!), test, back to inherit
        r_ai_save = dc.post(
            f"/projects/{proj_id}/ai/",
            {"action": "save", "inherit_global_ai": "0", "provider": "builtin", "model": "udb-deterministic-v1", "temperature": "0.0", "max_rows": "100"},
            follow=True,
        )
        assert r_ai_save.status_code == 200
        assert r_ai_save.redirect_chain[0][0] == f"/projects/{proj_id}/?tab=ai&msg=AI+configuration+saved."
        assert b"Connected Project AI Provider" in r_ai_save.content
        assert b"Quick Connect from AI API Providers" in r_ai_save.content
        assert b"pja-edit-btn" in r_ai_save.content
        assert b'name="action" value="delete"' in r_ai_save.content
        assert b"AI configuration saved." in r_ai_save.content
        assert b"pja-wizard-root" in r_ai_save.content
        assert dc.post(f"/projects/{proj_id}/ai/", {"action": "test"}).status_code == 302

        # Delete project-specific AI config -> resets to inherit_global_ai=True
        r_ai_del = dc.post(f"/projects/{proj_id}/ai/", {"action": "delete"}, follow=True)
        assert r_ai_del.status_code == 200
        assert api.get(f"/api/v1/projects/{proj_id}").json()["inherit_global_ai"] is True
        assert api.get(f"/api/v1/projects/{proj_id}/ai-config").json()["project_config"] is None
        assert "project.ai_config_deleted" in [a["action"] for a in api.get(f"/api/v1/projects/{proj_id}/audit").json()]

        # Quick-connect from an already-saved global AI API provider
        r_g = api.put("/api/v1/ai/config", json={"provider": "ollama", "model": "qwen2.5-coder:7b", "base_url": "http://127.0.0.1:11434/v1"})
        assert r_g.status_code == 200
        r_conn = dc.post(f"/projects/{proj_id}/ai/", {"action": "connect_global", "provider_id": "ollama"}, follow=True)
        assert r_conn.status_code == 200
        assert b"Connected" in r_conn.content
        pcfg = api.get(f"/api/v1/projects/{proj_id}/ai-config").json()["project_config"]
        assert pcfg["provider"] == "ollama"
        assert pcfg["model"] == "qwen2.5-coder:7b"

        # Restore global AI back to offline builtin so Live Chat runs deterministically
        assert api.put("/api/v1/ai/config", json={"provider": "builtin", "model": "udb-deterministic-v1"}).status_code == 200
        assert dc.post(f"/projects/{proj_id}/ai/", {"action": "save", "inherit_global_ai": "1"}).status_code == 302

        # AJAX models endpoint: preset OK, SSRF metadata IP blocked (400)
        r_models = dc.post(
            f"/projects/{proj_id}/ai/models/",
            data=json.dumps({"provider": "builtin"}),
            content_type="application/json",
        )
        assert r_models.status_code == 200
        r_ssrf = dc.post(
            f"/projects/{proj_id}/ai/models/",
            data=json.dumps({"provider": "custom", "base_url": "http://169.254.169.254/latest/meta-data"}),
            content_type="application/json",
        )
        assert r_ssrf.status_code == 400

        # 6. Access Policy: trust mode signed_hmac + expose_sql toggle + role upsert/delete
        assert dc.post(
            f"/projects/{proj_id}/update/",
            {
                "tab": "policy",
                "trust_mode": "signed_hmac",
                "user_signing_secret": "test-hmac-secret-123",
                "expose_sql_present": "1",
                "expose_sql": "1",
                "allow_system_catalogs_present": "1",
            },
        ).status_code == 302

        v_before = api.get(f"/api/v1/projects/{proj_id}").json()["policy_version"]
        assert dc.post(
            f"/projects/{proj_id}/roles/",
            {"action": "upsert", "role_name": "viewer", "allowed_tables": "orders", "max_rows": "25"},
        ).status_code == 302
        v_after_add = api.get(f"/api/v1/projects/{proj_id}").json()["policy_version"]
        assert v_after_add == v_before + 1

        assert dc.post(
            f"/projects/{proj_id}/roles/",
            {"action": "delete", "role_name": "viewer"},
        ).status_code == 302
        v_after_del = api.get(f"/api/v1/projects/{proj_id}").json()["policy_version"]
        assert v_after_del == v_after_add + 1
        audit_actions = [a["action"] for a in api.get(f"/api/v1/projects/{proj_id}/audit").json()]
        assert "project.role_policy_deleted" in audit_actions

        # 7. API Keys full lifecycle + stored-XSS key-name safety check
        evil_name = "Bob');alert(1)//"
        r_kcreate = dc.post(
            f"/projects/{proj_id}/keys/",
            {"action": "create", "name": evil_name, "expires_in_days": "30", "rate_limit_rpm": "20"},
        )
        assert r_kcreate.status_code == 302
        r_keys_page = dc.get(f"/projects/{proj_id}/?tab=keys")
        assert r_keys_page.status_code == 200
        # Floating Create/Rotate modal shows full secret automatically
        assert b"pjk-created-modal" in r_keys_page.content
        assert b"pjk-once-secret-input" in r_keys_page.content
        # No inline onsubmit JavaScript breakout! Uses custom in-page confirmation modal.
        assert b"onsubmit=" not in r_keys_page.content
        assert b"pjk-confirm-modal" in r_keys_page.content

        # Refresh clears one-time secret modal
        r_keys_refresh = dc.get(f"/projects/{proj_id}/?tab=keys")
        assert b"pjk-created-modal" not in r_keys_refresh.content

        key_list = api.get(f"/api/v1/projects/{proj_id}/api-keys").json()
        key_id = key_list[0]["id"]

        # Edit/Rename, Rotate, Revoke, Delete
        assert dc.post(
            f"/projects/{proj_id}/keys/",
            {"action": "edit", "key_id": key_id, "name": "Prod Key", "rate_limit_rpm": "50"},
        ).status_code == 302
        assert dc.post(f"/projects/{proj_id}/keys/", {"action": "rotate", "key_id": key_id}).status_code == 302
        r_rot_page = dc.get(f"/projects/{proj_id}/?tab=keys")
        assert b"pjk-created-modal" in r_rot_page.content
        assert b"pjk-once-secret-input" in r_rot_page.content
        new_key_list = api.get(f"/api/v1/projects/{proj_id}/api-keys").json()
        new_key_id = next(k["id"] for k in new_key_list if k["status"] == "active")
        assert dc.post(f"/projects/{proj_id}/keys/", {"action": "revoke", "key_id": new_key_id}).status_code == 302
        assert dc.post(f"/projects/{proj_id}/keys/", {"action": "delete", "key_id": key_id}).status_code == 302

        # Create fresh active key & activate project
        fresh = api.post(f"/api/v1/projects/{proj_id}/api-keys", json={"name": "live-key"}).json()
        raw_secret = fresh["secret"]
        assert dc.post(f"/projects/{proj_id}/status/", {"action": "activate"}).status_code == 302

        # /v1/project/me & /v1/catalog/status succeed in signed_hmac mode without end-user headers,
        # while /v1/chat/completions STILL strictly requires signed X-RAD-User-* headers!
        assert api.get("/v1/project/me", headers={"Authorization": f"Bearer {raw_secret}"}).status_code == 200
        assert api.get("/v1/catalog/status", headers={"Authorization": f"Bearer {raw_secret}"}).status_code == 200
        assert api.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_secret}"},
            json={"messages": [{"role": "user", "content": "show orders"}]},
        ).status_code == 403

        # 8. Live Chat AJAX invalid numeric param -> 400 (not 500)
        r_chat_bad = dc.post(
            f"/projects/{proj_id}/chat/send/",
            data=json.dumps({"question": "show orders", "max_rows": "bad"}),
            content_type="application/json",
        )
        assert r_chat_bad.status_code == 400

        # Valid live chat send, history, clear
        r_chat_ok = dc.post(
            f"/projects/{proj_id}/chat/send/",
            data=json.dumps({"question": "show orders"}),
            content_type="application/json",
        )
        assert r_chat_ok.status_code == 200
        assert r_chat_ok.json()["ok"] is True
        assert "S1" not in json.dumps(r_chat_ok.json()["rows"])  # blocked column excluded!
        assert len(dc.get(f"/projects/{proj_id}/chat/history/").json()["turns"]) == 1
        assert dc.post(f"/projects/{proj_id}/chat/clear/").json()["cleared"] is True

        # 9. Integration Hub Diagnostic Tester + log filters
        r_diag = dc.post(
            "/integrations/test/",
            {"project_id": proj_id, "question": "show orders"},
        )
        assert r_diag.status_code == 302
        r_int_after = dc.get(f"/integrations/?project_id={proj_id}&log_project={proj_id}&log_status=200")
        assert r_int_after.status_code == 200
        assert b"Sample Answer:" in r_int_after.content

        # 9b. Requests & Audit Excel (.xlsx) & CSV exports (valid OOXML + formula-injection guard)
        import io
        import xml.etree.ElementTree as ET
        import zipfile

        r_logs_page = dc.get(f"/projects/{proj_id}/?tab=logs")
        assert r_logs_page.status_code == 200
        assert b"Export Excel (.xlsx)" in r_logs_page.content

        r_xlsx = dc.get(f"/projects/{proj_id}/logs/export/?format=xlsx")
        assert r_xlsx.status_code == 200
        assert "spreadsheetml.sheet" in r_xlsx["Content-Type"]
        assert ".xlsx" in r_xlsx["Content-Disposition"]
        with zipfile.ZipFile(io.BytesIO(r_xlsx.content)) as zf:
            names = set(zf.namelist())
            assert {"[Content_Types].xml", "xl/workbook.xml", "xl/styles.xml", "xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml", "xl/worksheets/sheet3.xml"} <= names
            for xml_name in names:
                if xml_name.endswith(".xml") or xml_name.endswith(".rels"):
                    ET.fromstring(zf.read(xml_name))
            wb_txt = zf.read("xl/workbook.xml").decode("utf-8")
            assert "Summary" in wb_txt and "Requests" in wb_txt and "Audit Trail" in wb_txt

        r_csv = dc.get(f"/projects/{proj_id}/logs/export/?format=csv")
        assert r_csv.status_code == 200
        assert "text/csv" in r_csv["Content-Type"]
        assert ".csv" in r_csv["Content-Disposition"]
        assert b"Record Type" in r_csv.content

        from rad_sdb.apps.dashboard.excel_export import _safe_text
        assert _safe_text("=CMD|' /C calc'!A0").startswith("'")
        assert _safe_text("@SUM(1,2)").startswith("'")
        assert _safe_text("normal") == "normal"

        # 10. Pause, Resume, Archive, Restore, Permanent Delete (unconfirmed rejected, confirmed succeeds)
        assert dc.post(f"/projects/{proj_id}/status/", {"action": "pause"}).status_code == 302
        assert api.get(f"/api/v1/projects/{proj_id}").json()["status"] == "paused"
        assert dc.post(f"/projects/{proj_id}/status/", {"action": "resume"}).status_code == 302
        assert dc.post(f"/projects/{proj_id}/status/", {"action": "archive"}).status_code == 302
        assert dc.post(f"/projects/{proj_id}/status/", {"action": "resume"}).status_code == 302

        r_del_no = dc.post(f"/projects/{proj_id}/status/", {"action": "delete_permanent"})
        assert r_del_no.status_code == 302
        assert "err=" in r_del_no.url
        r_del_yes = dc.post(f"/projects/{proj_id}/status/", {"action": "delete_permanent", "confirm_delete": "yes"})
        assert r_del_yes.status_code == 302
        assert r_del_yes.url.startswith("/projects/")
        # External DB intact
        conn = sqlite3.connect(db_path)
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 2
        conn.close()


def test_api_validation_idor_and_ssrf_guards(tmp_path: Path) -> None:
    api, _dc, src_id, snap_id, _db_path = _build_env(tmp_path)
    p1 = api.post("/api/v1/projects", json={"name": "P1", "source_id": src_id, "active_snapshot_id": snap_id}).json()["id"]
    p2 = api.post("/api/v1/projects", json={"name": "P2", "source_id": src_id, "active_snapshot_id": snap_id}).json()["id"]

    # Cross-project IDOR on API key edit/revoke/delete -> 404
    k1_id = api.post(f"/api/v1/projects/{p1}/api-keys", json={"name": "k1"}).json()["api_key"]["id"]
    assert api.patch(f"/api/v1/projects/{p2}/api-keys/{k1_id}", json={"name": "hijack"}).status_code == 404
    assert api.post(f"/api/v1/projects/{p2}/api-keys/{k1_id}/revoke").status_code == 404
    assert api.delete(f"/api/v1/projects/{p2}/api-keys/{k1_id}").status_code == 404

    # Malformed numeric inputs -> 400 ValidationError (never 500)
    assert api.post("/api/v1/projects", json={"name": "Bad", "max_rows": "abc"}).status_code == 400
    assert api.post(f"/api/v1/projects/{p1}/api-keys", json={"name": "bad", "expires_in_days": "xyz"}).status_code == 400
    assert api.patch(f"/api/v1/projects/{p1}/api-keys/{k1_id}", json={"rate_limit_rpm": "oops"}).status_code == 400
    assert api.put(
        f"/api/v1/projects/{p1}/ai-config",
        json={"inherit_global_ai": False, "provider": "builtin", "temperature": "notfloat"},
    ).status_code == 400

    # SSRF metadata IP blocked on PUT /ai-config and POST /ai-config/models
    assert api.put(
        f"/api/v1/projects/{p1}/ai-config",
        json={"inherit_global_ai": False, "provider": "custom", "base_url": "http://169.254.169.254/latest/meta-data"},
    ).status_code == 400
    assert api.post(
        f"/api/v1/projects/{p1}/ai-config/models",
        json={"provider": "custom", "base_url": "http://169.254.169.254/latest/meta-data"},
    ).status_code == 400
    assert api.post(
        f"/api/v1/projects/{p1}/ai-config/models",
        json={"provider": "custom", "base_url": "file:///etc/passwd"},
    ).status_code == 400
