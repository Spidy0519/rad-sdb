"""Tests for single-connected-DB default architecture, explicit sidecar policy, and legacy migration."""

from __future__ import annotations

import json
import secrets
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rad_sdb import RADClient
from rad_sdb.apps.api.main import build_container, create_app
from rad_sdb.core.config import Settings
from rad_sdb.core.errors import ValidationError
from rad_sdb.core.secrets import DefaultSecretResolver
from rad_sdb.metadata.models import DataSource, ProviderType
from rad_sdb.storage.connection_registry import ConnectionRegistry
from rad_sdb.storage.control_db import ControlDatabase
from rad_sdb.storage.control_repositories import ProjectRepository, ProjectSessionRepository
from rad_sdb.storage.in_db_manager import build_in_db_url, check_storage_permissions
from rad_sdb.storage.legacy_migrate import migrate_control_chat_to_in_db


def _make_sqlite(path: Path, sql: str) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()
    return path


def test_default_connect_creates_all_udb_tables_inside_source_and_no_metadata_db(tmp_path: Path) -> None:
    db_path = _make_sqlite(
        tmp_path / "app.db",
        "CREATE TABLE sales (id INTEGER PRIMARY KEY, amount REAL);"
        "INSERT INTO sales (amount) VALUES (120.0), (80.0);",
    )
    meta_db = tmp_path / "should_not_exist_metadata.db"
    tok = secrets.token_urlsafe(18)
    adm = {"Authorization": f"Bearer {tok}"}
    cfg = Settings(
        _env_file=None,
        environment="test",
        metadata_db_url=f"sqlite:///{meta_db.as_posix()}",
        connections_registry_path=str(tmp_path / "connections.json"),
        control_db_url=f"sqlite:///{(tmp_path / 'control.db').as_posix()}",
        secret_files_dir=str(tmp_path / "secrets"),
        ai_config_path=str(tmp_path / "ai.json"),
        ai_env_path=None,
        api_tokens=json.dumps({tok: {"user_id": "admin1", "workspace_ids": ["ws_default"], "roles": ["admin"]}}),
        allow_local_no_auth=False,
        prefer_os_keyring=False,
        auto_detect_schema_drift=False,
    )
    assert cfg.storage_mode == "in_db"

    tc = TestClient(create_app(cfg))
    src = tc.post(
        "/api/v1/sources",
        headers=adm,
        json={"name": "App DB", "provider": "sqlite", "database_name": str(db_path)},
    )
    assert src.status_code == 201, src.text
    src_id = src.json()["id"]
    scan = tc.post(f"/api/v1/sources/{src_id}/scans", headers=adm, json={})
    assert scan.status_code == 201, scan.text
    snap_id = scan.json()["snapshot"]["id"]

    # Create active project + API key and chat via RADClient
    pid = tc.post(
        "/api/v1/projects",
        headers=adm,
        json={"name": "MainApp", "source_id": src_id, "active_snapshot_id": snap_id},
    ).json()["id"]
    tc.put(
        f"/api/v1/projects/{pid}/permissions",
        headers=adm,
        json={"tables": [{"schema_name": "main", "table_name": "sales", "is_allowed": True}]},
    )
    tc.post(f"/api/v1/projects/{pid}/status", headers=adm, json={"action": "activate"})
    key = tc.post(
        f"/api/v1/projects/{pid}/api-keys", headers=adm, json={"name": "k", "scopes": ["chat"]}
    ).json()["secret"]

    rad = RADClient(api_key=key, client=tc)
    r = rad.chat("Show sales", session_id="cust_01")
    assert r.answer

    # No separate metadata.db created!
    assert not meta_db.exists()

    # All metadata, chat, and memory tables live in app.db
    conn = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {
            "_udb_workspaces",
            "_udb_snapshots",
            "_udb_schema_objects",
            "_udb_column_defs",
            "_udb_chat_sessions",
            "_udb_chat_turns",
            "_udb_memory_summaries",
            "_udb_memory_context",
        } <= tables
        assert conn.execute("SELECT COUNT(*) FROM _udb_chat_turns").fetchone()[0] == 1
    finally:
        conn.close()

    # Restarting preserves conversation with zero duplicate tables
    tc2 = TestClient(create_app(cfg))
    rad2 = RADClient(api_key=key, client=tc2)
    hist = rad2.get_messages("cust_01")
    assert hist["total"] == 2


def test_non_relational_engines_refuse_silent_sidecar(tmp_path: Path) -> None:
    resolver = DefaultSecretResolver(allowed_file_dir=str(tmp_path / "secrets"))
    for prov in (ProviderType.MONGODB, ProviderType.SNOWFLAKE, ProviderType.DATABRICKS):
        src = DataSource(
            id=f"src_{prov.value}",
            workspace_id="ws_default",
            name=prov.value,
            provider=prov,
            host="127.0.0.1",
            database_name="analytics",
        )
        with pytest.raises(ValidationError, match="No separate SQLite database was created"):
            build_in_db_url(src, resolver, allow_sidecar_catalog=False)
        perm = check_storage_permissions(src, resolver, allow_sidecar_catalog=False)
        assert perm["ready"] is False
        assert "IN_DB_RELATIONAL_TABLES" in perm["missing_permissions"]


def test_legacy_separate_rejected_without_explicit_opt_in(tmp_path: Path) -> None:
    cfg = Settings(
        _env_file=None,
        storage_mode="separate",
        allow_legacy_separate=False,
        metadata_db_url=f"sqlite:///{(tmp_path / 'm.db').as_posix()}",
    )
    with pytest.raises(ValueError, match="UDB_ALLOW_LEGACY_SEPARATE"):
        build_container(cfg)


def test_migrate_control_chat_to_in_db_is_idempotent_and_non_destructive(tmp_path: Path) -> None:
    db_path = _make_sqlite(tmp_path / "target.db", "CREATE TABLE orders (id INTEGER PRIMARY KEY);")
    cdb = ControlDatabase(f"sqlite:///{(tmp_path / 'control.db').as_posix()}")
    cdb.create_schema()
    proj_repo = ProjectRepository(cdb)
    sess_repo = ProjectSessionRepository(cdb)
    reg = ConnectionRegistry(tmp_path / "connections.json")
    resolver = DefaultSecretResolver(allowed_file_dir=str(tmp_path / "secrets"))

    src = DataSource(
        id="src_mig_1",
        workspace_id="ws_default",
        name="TargetDB",
        provider=ProviderType.SQLITE,
        database_name=str(db_path),
    )
    reg.create(src)
    proj = proj_repo.create(workspace_id="ws_default", name="MigProj", source_id=src.id)
    smap = sess_repo.get_or_create(
        project_id=proj["id"],
        external_user_id="u1",
        external_session_id="ext_1",
        source_id=src.id,
        snapshot_id=None,
    )
    sess_repo.append_exchange(
        session_mapping_id=smap["id"],
        user_content="Show orders",
        assistant_content="Found 0 orders.",
    )

    try:
        # 1. Dry-run reports counts without writing into target.db
        dry = migrate_control_chat_to_in_db(
            control_db=cdb, connections=reg, secret_resolver=resolver, dry_run=True
        )
        assert dry.sessions_migrated == 1
        assert dry.messages_migrated == 2
        assert not dry.errors

        # 2. Apply copies into target.db _udb_chat_* tables
        res1 = migrate_control_chat_to_in_db(
            control_db=cdb, connections=reg, secret_resolver=resolver, dry_run=False
        )
        assert res1.sessions_migrated == 1
        assert res1.messages_migrated == 2
        assert res1.messages_skipped == 0
        assert not res1.errors

        # 3. Re-run skips duplicates cleanly
        res2 = migrate_control_chat_to_in_db(
            control_db=cdb, connections=reg, secret_resolver=resolver, dry_run=False
        )
        assert res2.messages_migrated == 0
        assert res2.messages_skipped == 2

        # 4. Legacy control.db rows remain untouched
        _sm, legacy_msgs, total = sess_repo.get_messages(
            project_id=proj["id"], external_user_id="u1", external_session_id="ext_1"
        )
        assert total == 2 and len(legacy_msgs) == 2

        # 5. target.db now holds the migrated turn
        conn = sqlite3.connect(db_path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM _udb_chat_sessions").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM _udb_chat_turns").fetchone()[0] == 1
        finally:
            conn.close()
    finally:
        cdb.dispose()
