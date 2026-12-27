"""Shared fixtures for UDIP tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "school"
SCHOOL_SEED_SQL = FIXTURES_DIR / "seed_sqlite.sql"
SCHOOL_MIGRATE_SQL = FIXTURES_DIR / "migrate_add_column.sql"
EDUCATION_MODEL_YAML = FIXTURES_DIR / "education_model.yaml"


@pytest.fixture
def school_sqlite_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "school_source.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(SCHOOL_SEED_SQL.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()
    return db_path
