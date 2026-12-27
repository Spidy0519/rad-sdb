"""Database engine, session factory, and schema bootstrap for the metadata DB."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker

from .base import Base


def _coerce_url(db_url: str | URL) -> URL:
    return db_url if isinstance(db_url, URL) else make_url(db_url)


def _ensure_sqlite_parent(db_url: str | URL) -> None:
    url = _coerce_url(db_url)
    if url.get_backend_name() == "sqlite" and url.database and url.database != ":memory:":
        Path(url.database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def create_metadata_engine(db_url: str | URL) -> Engine:
    """Create a SQLAlchemy engine for PostgreSQL or SQLite metadata storage."""
    _ensure_sqlite_parent(db_url)
    url = _coerce_url(db_url)
    if url.get_backend_name() == "sqlite":
        engine = create_engine(
            url,
            connect_args={"check_same_thread": False, "timeout": 15},
            future=True,
        )

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _conn_record) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            if url.database != ":memory:":
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

        return engine

    return create_engine(url, pool_pre_ping=True, future=True)


class MetadataDatabase:
    """Owns the metadata DB engine and session maker."""

    def __init__(self, db_url: str | URL) -> None:
        self.db_url = _coerce_url(db_url).render_as_string(hide_password=True)
        self.engine = create_metadata_engine(db_url)
        self._session_factory = sessionmaker(
            bind=self.engine, autoflush=False, expire_on_commit=False, class_=Session
        )

    def create_schema(self) -> None:
        """Create tables (used in local dev/tests; production uses Alembic)."""
        from . import models as _models  # noqa: F401

        Base.metadata.create_all(self.engine)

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
