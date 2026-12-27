"""Wheel-safe programmatic Alembic migration runner (works from any cwd after PyPI install)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config


def upgrade_metadata_db(db_url: str, revision: str = "head") -> None:
    """Run Alembic migrations against ``db_url`` without relying on repo-root ``alembic.ini``."""
    alembic_dir = Path(__file__).resolve().parent / "alembic"
    cfg = Config()
    cfg.set_main_option("script_location", str(alembic_dir))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, revision)
