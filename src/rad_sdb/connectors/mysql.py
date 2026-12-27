"""MySQL read-only schema introspection connector (requires ``rad-sdb[mysql]``)."""

from __future__ import annotations

import re

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.engine import URL

from rad_sdb.core.errors import ConnectorError
from rad_sdb.core.secrets import SecretResolver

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

_SYSTEM_SCHEMAS = frozenset({"information_schema", "mysql", "performance_schema", "sys"})


class MySQLConnector:
    """Introspects MySQL / MariaDB using SQLAlchemy 2.x with read-only session enforcement."""

    provider = "mysql"

    def __init__(self, spec: SourceConnectionSpec, secret_resolver: SecretResolver) -> None:
        self._spec = spec
        self._resolver = secret_resolver
        self._engine: Engine | None = None

    def _get_engine(self) -> Engine:
        if self._engine is not None:
            return self._engine
        try:
            import pymysql  # noqa: F401
        except ImportError as exc:
            raise ConnectorError(
                "MySQL driver not installed. Install with: pip install rad-sdb[mysql]"
            ) from exc

        password = self._resolver.resolve(self._spec.secret_ref)
        url = URL.create(
            drivername="mysql+pymysql",
            username=self._spec.username,
            password=password,
            host=self._spec.host or "localhost",
            port=self._spec.port or 3306,
            database=self._spec.database_name,
        )
        engine = create_engine(url, pool_pre_ping=True, future=True)

        @event.listens_for(engine, "connect")
        def _set_read_only(dbapi_conn, _conn_record) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            cur.close()

        self._engine = engine
        return engine

    def capabilities(self) -> ConnectorCapabilities:
        ver = None
        if self._engine is not None:
            ver = fetch_scalar_version(self._engine, "SELECT VERSION()")
        return ConnectorCapabilities(
            provider=self.provider,
            schemas=True,
            views=True,
            materialized_views=False,
            check_constraints=True,
            comments=True,
            partial_indexes=False,
            enum_values=True,
            read_only_session_enforced=True,
            server_version=ver,
        )

    def _check_read_only_grants(self, engine: Engine) -> bool:
        """Inspect granted privilege clauses (before ' ON ') so DB names don't trigger false positives."""
        write_priv_re = re.compile(
            r"\b(?:ALL\s+PRIVILEGES|INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|GRANT\s+OPTION|SUPER|FILE|LOCK\s+TABLES)\b"
        )
        try:
            with engine.connect() as conn:
                grants = [str(row[0]).upper() for row in conn.execute(text("SHOW GRANTS")).all()]
            for grant in grants:
                priv_part = grant.split(" ON ", 1)[0]
                if write_priv_re.search(priv_part):
                    return False
                if grant.startswith("GRANT `") or " TO " in grant and " ON " not in grant:
                    # Role grants cannot be proven read-only without expanding roles
                    return False
            return bool(grants)
        except Exception:
            return False

    def test_connection(self) -> ConnectionTestResult:
        try:
            engine = self._get_engine()
            with engine.connect() as conn:
                ver = conn.execute(text("SELECT VERSION()")).scalar()
            ro = self._check_read_only_grants(engine)
            return ConnectionTestResult(
                ok=True,
                provider=self.provider,
                server_version=str(ver) if ver else None,
                read_only_verified=ro,
                message=(
                    "Connected to MySQL (read-only grants verified)."
                    if ro
                    else "Connected to MySQL (account has write privileges; scans and AI queries still run in read-only session + AST guard)."
                ),
            )
        except ConnectorError:
            raise
        except Exception as exc:
            return ConnectionTestResult(
                ok=False,
                provider=self.provider,
                read_only_verified=False,
                message=f"MySQL connection failed: {exc}",
            )

    def compute_live_fingerprint(self) -> LiveSchemaFingerprint:
        engine = self._get_engine()
        with engine.connect() as conn:
            rows = [
                tuple(r)
                for r in conn.execute(
                    text(
                        "SELECT table_name, column_name, column_type, is_nullable, column_key "
                        "FROM information_schema.columns "
                        "WHERE table_schema = :db AND table_name NOT LIKE '\\_udb\\_%' "
                        "ORDER BY table_name, ordinal_position"
                    ),
                    {"db": self._spec.database_name},
                ).all()
            ]
            tables = {str(r[0]) for r in rows}
        return LiveSchemaFingerprint(
            fingerprint_hash=hash_fingerprint_rows(rows),
            object_count=len(tables),
            column_count=len(rows),
        )

    def list_schemas(self) -> list[str]:
        if self._spec.include_schemas:
            return sorted(s for s in self._spec.include_schemas if s not in self._spec.exclude_schemas)
        return [self._spec.database_name] if self._spec.database_name not in _SYSTEM_SCHEMAS else []

    def discover_objects(self, schema_name: str) -> list[tuple[str, str]]:
        engine = self._get_engine()
        inspector = inspect(engine)
        items: list[tuple[str, str]] = []
        for tbl in sorted(inspector.get_table_names(schema=schema_name)):
            if is_internal_metadata_object(tbl, schema_name):
                continue
            items.append((tbl, "table"))
        for view in sorted(inspector.get_view_names(schema=schema_name)):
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
            inspect_schema_arg=schema_name,
            support_check_constraints=True,
            support_comments=True,
        )

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
