"""PostgreSQL read-only schema introspection connector (requires ``rad-sdb[postgres]``)."""

from __future__ import annotations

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

_SYSTEM_SCHEMAS = frozenset({"pg_catalog", "information_schema", "pg_toast"})


class PostgresConnector:
    """Introspects PostgreSQL with ``default_transaction_read_only = on``."""

    provider = "postgres"

    def __init__(self, spec: SourceConnectionSpec, secret_resolver: SecretResolver) -> None:
        self._spec = spec
        self._resolver = secret_resolver
        self._engine: Engine | None = None

    def _get_engine(self) -> Engine:
        if self._engine is not None:
            return self._engine
        try:
            import psycopg  # noqa: F401
        except ImportError as exc:
            raise ConnectorError(
                "PostgreSQL driver not installed. Install with: pip install rad-sdb[postgres]"
            ) from exc

        password = self._resolver.resolve(self._spec.secret_ref)
        url = URL.create(
            drivername="postgresql+psycopg",
            username=self._spec.username,
            password=password,
            host=self._spec.host or "localhost",
            port=self._spec.port or 5432,
            database=self._spec.database_name,
        )
        engine = create_engine(url, pool_pre_ping=True, future=True)

        @event.listens_for(engine, "connect")
        def _set_read_only(dbapi_conn, _conn_record) -> None:
            with dbapi_conn.cursor() as cur:
                cur.execute("SET default_transaction_read_only = on")

        self._engine = engine
        return engine

    def capabilities(self) -> ConnectorCapabilities:
        ver = None
        if self._engine is not None:
            ver = fetch_scalar_version(self._engine, "SHOW server_version")
        return ConnectorCapabilities(
            provider=self.provider,
            schemas=True,
            views=True,
            materialized_views=True,
            check_constraints=True,
            comments=True,
            partial_indexes=True,
            enum_values=True,
            read_only_session_enforced=True,
            server_version=ver,
        )

    def _check_read_only_grants(self, engine: Engine) -> bool:
        """Check actual PostgreSQL role privileges instead of our own session SET."""
        try:
            with engine.connect() as conn:
                is_super = conn.execute(
                    text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
                ).scalar()
                if is_super:
                    return False
                write_privs = conn.execute(
                    text(
                        "SELECT 1 FROM information_schema.role_table_grants "
                        "WHERE grantee = current_user "
                        "AND privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER') "
                        "AND table_schema NOT IN ('pg_catalog', 'information_schema', 'udb_meta') "
                        "LIMIT 1"
                    )
                ).scalar()
                return write_privs is None
        except Exception:
            return False

    def test_connection(self) -> ConnectionTestResult:
        try:
            engine = self._get_engine()
            with engine.connect() as conn:
                ver = conn.execute(text("SHOW server_version")).scalar()
            ro = self._check_read_only_grants(engine)
            return ConnectionTestResult(
                ok=True,
                provider=self.provider,
                server_version=str(ver) if ver else None,
                read_only_verified=ro,
                message=(
                    "Connected to PostgreSQL (read-only grants verified)."
                    if ro
                    else "Connected to PostgreSQL (account has write privileges; scans and AI queries still run in read-only session + AST guard)."
                ),
            )
        except ConnectorError:
            raise
        except Exception as exc:
            return ConnectionTestResult(
                ok=False,
                provider=self.provider,
                read_only_verified=False,
                message=f"PostgreSQL connection failed: {exc}",
            )

    def compute_live_fingerprint(self) -> LiveSchemaFingerprint:
        engine = self._get_engine()
        with engine.connect() as conn:
            rows = [
                tuple(r)
                for r in conn.execute(
                    text(
                        "SELECT table_schema, table_name, column_name, data_type, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_schema NOT IN ('pg_catalog', 'information_schema', 'pg_toast', 'udb_meta') "
                        "AND table_name NOT LIKE '_udb_%' "
                        "ORDER BY table_schema, table_name, ordinal_position"
                    )
                ).all()
            ]
            tables = {(str(r[0]), str(r[1])) for r in rows}
        return LiveSchemaFingerprint(
            fingerprint_hash=hash_fingerprint_rows(rows),
            object_count=len(tables),
            column_count=len(rows),
        )

    def list_schemas(self) -> list[str]:
        engine = self._get_engine()
        inspector = inspect(engine)
        all_schemas = sorted(inspector.get_schema_names())
        if self._spec.include_schemas:
            selected = [s for s in all_schemas if s in self._spec.include_schemas]
        else:
            selected = [
                s
                for s in all_schemas
                if s not in _SYSTEM_SCHEMAS
                and not s.startswith("pg_temp")
                and s.lower() != "udb_meta"
            ]
        return [s for s in selected if s not in self._spec.exclude_schemas]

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
        try:
            for mview in sorted(inspector.get_materialized_view_names(schema=schema_name)):
                if is_internal_metadata_object(mview, schema_name):
                    continue
                items.append((mview, "materialized_view"))
        except NotImplementedError:
            pass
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
