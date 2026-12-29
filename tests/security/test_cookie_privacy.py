"""Verify raw project API keys and diagnostic sample rows never leak into session cookies."""

from __future__ import annotations

import base64
import os
import re
import sqlite3
from pathlib import Path

import django
from django.test import Client as DjangoClient
from fastapi.testclient import TestClient

from rad_sdb.apps.api.main import create_app
from rad_sdb.core.config import Settings
from rad_sdb.sdk.client import UDBClient


def _cookie_contains(dj: DjangoClient, needle: str) -> bool:
    for cookie in dj.cookies.values():
        val = cookie.value
        if needle in val:
            return True
        # Django signed cookies are base64url (optional leading '.') before ':'
        payload = val.lstrip(".").split(":", 1)[0]
        pad = "=" * (-len(payload) % 4)
        try:
            decoded = base64.urlsafe_b64decode(payload + pad).decode("utf-8", errors="ignore")
            if needle in decoded:
                return True
        except Exception:
            pass
    return False


def test_raw_api_key_never_stored_in_session_cookie(tmp_path: Path, monkeypatch) -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rad_sdb.apps.dashboard.settings")
    django.setup()
    db = tmp_path / "cookie_test.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT); INSERT INTO items VALUES (1, 'ok');")
    con.commit()
    con.close()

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
    with TestClient(app) as api_client:
        src_id = api_client.post(
            "/api/v1/sources",
            json={"name": "CookieDB", "provider": "sqlite", "database_name": str(db)},
        ).json()["id"]
        snap_id = api_client.post(f"/api/v1/sources/{src_id}/scans", json={}).json()["snapshot"]["id"]
        proj_id = api_client.post(
            "/api/v1/projects",
            json={"name": "CookieProj", "source_id": src_id, "active_snapshot_id": snap_id},
        ).json()["id"]

        from rad_sdb.apps.dashboard import views as dv

        class _TestUDBClient(UDBClient):
            def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
                self._client = api_client

            def close(self) -> None:
                pass

        monkeypatch.setattr(dv, "_client", lambda: _TestUDBClient())
        monkeypatch.setattr("rad_sdb.apps.dashboard.project_views._client", lambda: _TestUDBClient())

        dj = DjangoClient()
        resp = dj.post(f"/projects/{proj_id}/keys/", {"action": "create", "name": "k1"})
        assert resp.status_code == 302
        # Cookie must NEVER contain plaintext rad_pk_ key!
        assert not _cookie_contains(dj, "rad_pk_"), "Raw API key leaked into Django session cookie!"

        # Follow redirect once -> key shown ONCE on page
        page1 = dj.get(f"/projects/{proj_id}/?tab=keys")
        assert page1.status_code == 200
        html1 = page1.content.decode("utf-8")
        match = re.search(r"rad_pk_[0-9a-f]{12}_[A-Za-z0-9_\-]+", html1)
        assert match is not None, "Expected generated one-time key on first render"
        raw_key = match.group(0)
        assert not _cookie_contains(dj, raw_key), "Generated raw API key leaked into cookie!"

        # Refresh -> exact raw key is GONE from stash and page
        page2 = dj.get(f"/projects/{proj_id}/?tab=keys")
        assert page2.status_code == 200
        html2 = page2.content.decode("utf-8")
        assert raw_key not in html2, "One-time API key re-appeared on refresh!"
