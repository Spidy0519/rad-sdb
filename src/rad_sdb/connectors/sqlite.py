"""SQLite read-only schema introspection connector."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import Engine, create_engine, event, inspect, text

from rad_sdb.core.errors import ConnectorError

from .base import (
    ConnectionTestResult,
    ConnectorCapabilities,
    LiveSchemaFingerprint,
    RawSchemaObject,
    SourceConnectionSpec,
)
from .common import (
    fetch_scalar_version,
    hash_fingerprint_rows,
    introspect_with_inspector,
    is_internal_metadata_object,
)


class SQLiteConnector:
    """Introspects a SQLite database opened strictly in read-only mode (``mode=ro``)."""

    provider = "sqlite"

    def __init__(self, spec: SourceConnectionSpec) -> None:
        self._spec = spec
        self._engine: Engine | None = None

    def _get_engine(self) -> Engine:
        if self._engine is not None:
            return self._engine
        db_target = self._spec.database_name
        if db_target == ":memory:":
            raise ConnectorError("In-memory SQLite cannot be scanned by a separate connection.")
        path = Path(db_target).expanduser().resolve()
        if not path.is_file():
            raise ConnectorError(f"SQLite database file not found: {db_target}")
        encoded = quote(path.as_posix(), safe="/:")
        ro_uri = f"file:{encoded}?mode=ro" if encoded.startswith("/") else f"file:///{encoded}?mode=ro"
        engine = create_engine(
            "sqlite://",
            creator=lambda: sqlite3.connect(ro_uri, uri=True, check_same_thread=False),
            future=True,
        )

        @event.listens_for(engine, "connect")
        def _enforce_ro(dbapi_conn, _conn_record) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA query_only=ON")
            cur.close()

        self._engine = engine
        return engine

    def capabilities(self) -> ConnectorCapabilities:
        ver = None
        if self._engine is not None:
            ver = fetch_scalar_version(self._engine, "SELECT sqlite_version()")
        return ConnectorCapabilities(
            provider=self.provider,
            schemas=False,
            views=True,
            materialized_views=False,
            check_constraints=True,
            comments=False,
            partial_indexes=True,
            enum_values=False,
            read_only_session_enforced=True,
            server_version=ver,
        )

    def test_connection(self) -> ConnectionTestResult:
        try:
            engine = self._get_engine()
            with engine.connect() as conn:
                ver = conn.execute(text("SELECT sqlite_version()")).scalar()
                ro_val = conn.execute(text("PRAGMA query_only")).scalar()
            return ConnectionTestResult(
                ok=True,
                provider=self.provider,
                server_version=str(ver) if ver else None,
                read_only_verified=bool(ro_val == 1),
                message="Connected to SQLite in read-only mode.",
            )
        except ConnectorError:
            raise
        except Exception as exc:
            return ConnectionTestResult(
                ok=False,
                provider=self.provider,
                read_only_verified=False,
                message=f"SQLite connection failed: {exc}",
            )

    def compute_live_fingerprint(self) -> LiveSchemaFingerprint:
        engine = self._get_engine()
        with engine.connect() as conn:
            rows = [
                (str(r[0]), str(r[1]), str(r[2] or ""))
                for r in conn.execute(
                    text(
                        "SELECT type, name, sql FROM sqlite_master "
                        "WHERE type IN ('table', 'view') "
                        "AND name NOT LIKE 'sqlite_%' "
                        "AND name NOT LIKE '_udb_%' "
                        "ORDER BY type, name"
                    )
                ).all()
            ]
            col_count = 0
            for _t, name, _sql in rows:
                safe_name = name.replace('"', '""')
                col_count += len(conn.execute(text(f'PRAGMA table_info("{safe_name}")')).all())
        return LiveSchemaFingerprint(
            fingerprint_hash=hash_fingerprint_rows(rows),
            object_count=len(rows),
            column_count=col_count,
        )

    def list_schemas(self) -> list[str]:
        if self._spec.include_schemas:
            return [s for s in self._spec.include_schemas if s not in self._spec.exclude_schemas]
        if "main" in self._spec.exclude_schemas:
            return []
        return ["main"]

    def discover_objects(self, schema_name: str) -> list[tuple[str, str]]:
        engine = self._get_engine()
        inspector = inspect(engine)
        items: list[tuple[str, str]] = []
        for tbl in sorted(inspector.get_table_names()):
            if tbl.startswith("sqlite_") or is_internal_metadata_object(tbl, schema_name):
                continue
            items.append((tbl, "table"))
        for view in sorted(inspector.get_view_names()):
            if is_internal_metadata_object(view, schema_name):
                continue
            items.append((view, "view"))
        return items

    def introspect_object(
        self, schema_name: str, object_name: str, object_type: str
    ) -> RawSchemaObject:
        engine = self._get_engine()
        return introspect_with_inspector(
            engine,
            schema_name,
            object_name,
            object_type,
            inspect_schema_arg=None,
            support_check_constraints=True,
            support_comments=False,
        )

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
