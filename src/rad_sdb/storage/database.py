"""Database engine, session factory, and schema bootstrap for the metadata DB."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker

from .base import Base

_CHAT_SESSION_OPTIONAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("user_id", "VARCHAR(128) NOT NULL DEFAULT '_admin'"),
    ("external_session_id", "VARCHAR(128) NOT NULL DEFAULT ''"),
    ("api_key_id", "VARCHAR(64)"),
    ("status", "VARCHAR(32) NOT NULL DEFAULT 'active'"),
    ("message_count", "INTEGER NOT NULL DEFAULT 0"),
    ("last_message_preview", "VARCHAR(500) NOT NULL DEFAULT ''"),
    ("last_message_at", "DATETIME"),
    ("expires_at", "DATETIME"),
)

_CHAT_TABLE_NAMES = frozenset(
    {"_udb_chat_sessions", "_udb_chat_turns", "_udb_memory_summaries", "_udb_memory_context"}
)

_CHAT_TURN_OPTIONAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("user_id", "VARCHAR(128) NOT NULL DEFAULT '_admin'"),
    ("external_session_id", "VARCHAR(128) NOT NULL DEFAULT ''"),
    ("seq", "INTEGER NOT NULL DEFAULT 0"),
    ("idempotency_key", "VARCHAR(128)"),
    ("assistant_content", "TEXT"),
    ("table_meta_json", "TEXT"),
    ("trace_json", "TEXT"),
)


def _mssql_or_pg_ddl(dialect: str, col_ddl: str) -> str:
    if dialect == "postgresql":
        return col_ddl.replace("DATETIME", "TIMESTAMPTZ")
    if dialect == "mssql":
        return col_ddl.replace("DATETIME", "DATETIME2").replace("TEXT", "NVARCHAR(MAX)")
    return col_ddl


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
        """Create metadata and chat tables idempotently and apply safe additive upgrades."""
        self.ensure_metadata_tables()
        self.ensure_chat_tables()

    def ensure_metadata_tables(self) -> None:
        """Create/upgrade the 16 catalog & semantic metadata tables independently of chat tables."""
        from . import models as _models  # noqa: F401

        tables = [tbl for name, tbl in Base.metadata.tables.items() if name not in _CHAT_TABLE_NAMES]
        Base.metadata.create_all(self.engine, tables=tables)

    def ensure_chat_tables(self) -> None:
        """Create/upgrade the 4 ``_udb_chat_*`` / ``_udb_memory_*`` tables independently."""
        from . import models as _models  # noqa: F401

        tables = [tbl for name, tbl in Base.metadata.tables.items() if name in _CHAT_TABLE_NAMES]
        Base.metadata.create_all(self.engine, tables=tables)
        self._ensure_columns("_udb_chat_sessions", _CHAT_SESSION_OPTIONAL_COLUMNS)
        self._ensure_columns("_udb_chat_turns", _CHAT_TURN_OPTIONAL_COLUMNS)
        self._backfill_chat_constraints()

    def _backfill_chat_constraints(self) -> None:
        """Safely backfill legacy empty keys and add partial unique index for idempotency."""
        insp = inspect(self.engine)
        dialect = self.engine.dialect.name
        with self.engine.begin() as conn:
            if insp.has_table("_udb_chat_sessions"):
                conn.execute(
                    text(
                        "UPDATE _udb_chat_sessions SET external_session_id = id "
                        "WHERE external_session_id IS NULL OR external_session_id = ''"
                    )
                )
            if insp.has_table("_udb_chat_turns") and dialect in ("sqlite", "postgresql"):
                conn.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_udb_ct_sess_idemp_nn "
                        "ON _udb_chat_turns (session_id, idempotency_key) "
                        "WHERE idempotency_key IS NOT NULL"
                    )
                )

    def _ensure_columns(self, table_name: str, columns: tuple[tuple[str, str], ...]) -> None:
        insp = inspect(self.engine)
        if not insp.has_table(table_name):
            return
        existing = {col["name"] for col in insp.get_columns(table_name)}
        missing = [(name, ddl) for name, ddl in columns if name not in existing]
        if not missing:
            return
        dialect = self.engine.dialect.name
        with self.engine.begin() as conn:
            for col_name, raw_ddl in missing:
                ddl = _mssql_or_pg_ddl(dialect, raw_ddl)
                if dialect == "mssql":
                    conn.execute(text(f"ALTER TABLE {table_name} ADD {col_name} {ddl}"))
                else:
                    conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {ddl}"))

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
