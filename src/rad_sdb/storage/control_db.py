"""Control-plane database wrapper isolated from source metadata DBs."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy import inspect, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker

from .control_models import ControlBase
from .database import create_metadata_engine

_PROJECT_OPTIONAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("expose_response", "BOOLEAN NOT NULL DEFAULT 1"),
    ("expose_tables", "BOOLEAN NOT NULL DEFAULT 0"),
    ("expose_structure", "BOOLEAN NOT NULL DEFAULT 0"),
    ("expose_trace", "BOOLEAN NOT NULL DEFAULT 0"),
    ("chat_retention_days", "INTEGER NOT NULL DEFAULT 0"),
)

_SESSION_OPTIONAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("title", "VARCHAR(200) NOT NULL DEFAULT 'New conversation'"),
    ("rolling_summary", "TEXT NOT NULL DEFAULT ''"),
    ("message_count", "INTEGER NOT NULL DEFAULT 0"),
    ("last_message_preview", "VARCHAR(500) NOT NULL DEFAULT ''"),
    ("updated_at", "DATETIME"),
)


class ControlDatabase:
    """Owns the engine and session factory for RAD-SDB's central control DB."""

    def __init__(self, db_url: str | URL) -> None:
        parsed = db_url if isinstance(db_url, URL) else make_url(db_url)
        self.db_url = parsed.render_as_string(hide_password=True)
        self.raw_url = db_url
        self.engine = create_metadata_engine(db_url)
        self._session_factory = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False, class_=Session
        )

    def create_schema(self) -> None:
        """Create control tables idempotently and apply safe additive column upgrades."""
        ControlBase.metadata.create_all(self.engine)
        self._ensure_columns("projects", _PROJECT_OPTIONAL_COLUMNS)
        self._ensure_columns("project_session_mappings", _SESSION_OPTIONAL_COLUMNS)
        self._backfill_session_updated_at()

    def _ensure_columns(self, table_name: str, columns: tuple[tuple[str, str], ...]) -> None:
        """Add missing columns on existing control tables safely without data loss."""
        insp = inspect(self.engine)
        if not insp.has_table(table_name):
            return
        existing = {col["name"] for col in insp.get_columns(table_name)}
        missing = [(name, ddl) for name, ddl in columns if name not in existing]
        if not missing:
            return
        with self.engine.begin() as conn:
            for col_name, ddl in missing:
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {ddl}"))

    def _backfill_session_updated_at(self) -> None:
        insp = inspect(self.engine)
        if not insp.has_table("project_session_mappings"):
            return
        existing = {col["name"] for col in insp.get_columns("project_session_mappings")}
        if "updated_at" in existing and "last_used_at" in existing:
            with self.engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE project_session_mappings "
                        "SET updated_at = COALESCE(last_used_at, created_at) "
                        "WHERE updated_at IS NULL"
                    )
                )

    @contextmanager
    def session(self) -> Generator[Session, None, None]:
        sess = self._session_factory()
        try:
            yield sess
            sess.commit()
        except Exception:
            sess.rollback()
            raise
        finally:
            sess.close()

    def dispose(self) -> None:
        self.engine.dispose()
