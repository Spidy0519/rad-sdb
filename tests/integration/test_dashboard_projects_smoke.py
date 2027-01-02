"""Smoke tests for upgraded Projects Dashboard, Project Workspace (+ Live Chat UI), and Integration Hub."""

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


def test_projects_and_integrations_tabs_smoke(tmp_path: Path) -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rad_sdb.apps.dashboard.settings")
    django.setup()

    db_path = tmp_path / "demo.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items (name) VALUES ('Book'), ('Pen')")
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
        json={"name": "Demo DB", "provider": "sqlite", "database_name": str(db_path)},
    ).json()["id"]
    snap_id = api.post(f"/api/v1/sources/{src_id}/scans", json={}).json()["snapshot"]["id"]
    proj_id = api.post(
        "/api/v1/projects",
        json={"name": "Demo Project", "source_id": src_id, "active_snapshot_id": snap_id},
    ).json()["id"]
    api.put(
        f"/api/v1/projects/{proj_id}/permissions",
        json={"tables": [{"table_name": "items", "is_allowed": True}]},
    )

    class _TestUDBClient(UDBClient):
        def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            self._client = api

        def close(self) -> None:
            pass

    dc = DjangoClient()
    with (
        patch("rad_sdb.apps.dashboard.views._client", lambda: _TestUDBClient()),
        patch("rad_sdb.apps.dashboard.project_views._client", lambda: _TestUDBClient()),
    ):
        # Existing tabs still work
        assert dc.get("/").status_code == 200
        assert dc.get("/overview/").status_code == 200
        assert dc.get("/settings/").status_code == 200

        # Upgraded Projects Dashboard
        r_list = dc.get("/projects/")
        assert r_list.status_code == 200
        assert b"Total Workspaces" in r_list.content
        assert b"Demo Project" in r_list.content

        r_new = dc.get("/projects/new/")
        assert r_new.status_code == 200

        # All 8 Project Workspace tabs (confirm new UI markers on policy, keys, ai, chat)
        for tab in ("overview", "chat", "catalog", "ai", "keys", "policy", "integration", "logs"):
            r_det = dc.get(f"/projects/{proj_id}/?tab={tab}")
            assert r_det.status_code == 200, f"tab={tab} failed: {r_det.status_code}"
            assert b"pj-ws-sidebar" in r_det.content
            assert b"pj-side-subnav" not in r_det.content
            assert b'class="pj-tabs"' not in r_det.content
            if tab == "chat":
                assert b"Settings &amp; Telemetry" in r_det.content
                assert b"pjc-cfg-max-rows" in r_det.content
                assert b"data-history-url=" in r_det.content
            if tab == "ai":
                assert b"pja-wizard-root" in r_det.content
                assert b"Active Global RAD-SDB AI Provider" in r_det.content
                assert b"Choose a provider" in r_det.content
            if tab == "keys":
                assert b"Create API Key" in r_det.content
                assert b"pjk-create-modal" in r_det.content
                assert b"pjk-edit-modal" in r_det.content
                assert b"pjk-confirm-modal" in r_det.content
            if tab == "policy":
                assert b"pjp-trust-card" in r_det.content
                assert b"Role-Based Table Restrictions" in r_det.content

        # Interactive AJAX Live Chat UI send -> persisted history GET -> clear -> empty history GET
        r_chat = dc.post(
            f"/projects/{proj_id}/chat/send/",
            data=json.dumps({"question": "show items"}),
            content_type="application/json",
        )
        assert r_chat.status_code == 200
        assert r_chat.json()["ok"] is True
        assert r_chat.json()["row_count"] == 2

        r_hist = dc.get(f"/projects/{proj_id}/chat/history/")
        assert r_hist.status_code == 200
        assert len(r_hist.json()["turns"]) == 1
        assert r_hist.json()["turns"][0]["question"] == "show items"

        r_clr = dc.post(f"/projects/{proj_id}/chat/clear/")
        assert r_clr.status_code == 200
        assert r_clr.json()["cleared"] is True

        r_hist_after = dc.get(f"/projects/{proj_id}/chat/history/")
        assert r_hist_after.status_code == 200
        assert r_hist_after.json()["turns"] == []

        # Upgraded Integration Hub with flow diagram, endpoints, error matrix, and 6 code tabs
        r_int = dc.get(f"/integrations/?project_id={proj_id}")
        assert r_int.status_code == 200
        assert b"Integration Hub" in r_int.content
        assert b"How External Integration Works" in r_int.content
        assert b"/v1/chat/completions" in r_int.content
        assert b"INVALID_API_KEY" in r_int.content
        assert b"SSE Streaming" in r_int.content
        assert b"Signed HMAC User" in r_int.content

        # Archived project MUST still appear visibly on /projects/ by default
        api.post(f"/api/v1/projects/{proj_id}/status", json={"action": "archive"})
        r_arch_list = dc.get("/projects/")
        assert r_arch_list.status_code == 200
        assert b"Demo Project" in r_arch_list.content
        assert b"Restore Project" in dc.get(f"/projects/{proj_id}/?tab=overview").content
