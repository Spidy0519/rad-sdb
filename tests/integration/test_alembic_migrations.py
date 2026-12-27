"""Smoke tests for Alembic migrations on an empty SQLite metadata database."""

from __future__ import annotations

import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_alembic_upgrade_and_downgrade_empty_db(tmp_path: Path, monkeypatch) -> None:
    db_url = f"sqlite:///{(tmp_path / 'alembic_test.db').as_posix()}"
    monkeypatch.setenv("UDB_METADATA_DB_URL", db_url)
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    tables = set(inspect(engine).get_table_names())
    assert {
        "_udb_workspaces",
        "_udb_data_sources",
        "_udb_scan_runs",
        "_udb_snapshots",
        "_udb_schema_objects",
        "_udb_column_defs",
        "_udb_constraint_defs",
        "_udb_index_defs",
        "_udb_snapshot_diffs",
        "_udb_scan_jobs",
        "_udb_reference_model_versions",
        "_udb_mapping_candidates",
        "_udb_mapping_evidence",
        "_udb_review_decisions",
        "_udb_schema_fingerprints",
        "_udb_search_index",
        "_udb_chat_sessions",
        "_udb_chat_turns",
    }.issubset(tables)
    engine.dispose()

    command.downgrade(cfg, "base")
    engine = create_engine(db_url)
    remaining = set(inspect(engine).get_table_names()) - {"alembic_version"}
    assert remaining == set()
    engine.dispose()
    os.environ.pop("UDB_METADATA_DB_URL", None)
