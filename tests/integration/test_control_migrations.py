"""Integration tests for isolated Control Plane DB migrations and zero source-DB pollution."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import create_engine, inspect

from rad_sdb.storage.base import Base
from rad_sdb.storage.control_models import ControlBase
from rad_sdb.storage.migrate import downgrade_control_db, upgrade_control_db


def test_control_base_is_isolated_from_source_metadata_base() -> None:
    overlap = set(Base.metadata.tables.keys()) & set(ControlBase.metadata.tables.keys())
    assert overlap == set()
    assert "projects" in ControlBase.metadata.tables
    assert "project_api_keys" in ControlBase.metadata.tables
    assert "projects" not in Base.metadata.tables


def test_control_alembic_upgrade_downgrade_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "control.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    upgrade_control_db(db_url)
    eng = create_engine(db_url)
    tables_up = set(inspect(eng).get_table_names())
    assert {
        "projects",
        "project_table_permissions",
        "project_ai_configs",
        "project_api_keys",
        "project_user_policies",
        "project_session_mappings",
        "project_request_logs",
        "project_audit_logs",
    }.issubset(tables_up)
    eng.dispose()

    downgrade_control_db(db_url)
    conn = sqlite3.connect(db_path)
    try:
        remaining = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if r[0] != "alembic_version"
        }
        assert "projects" not in remaining
    finally:
        conn.close()

    # Re-upgrade cleanly
    upgrade_control_db(db_url)
    eng2 = create_engine(db_url)
    assert "projects" in inspect(eng2).get_table_names()
    eng2.dispose()
