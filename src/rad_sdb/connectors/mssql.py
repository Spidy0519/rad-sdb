"""SQL Server (MSSQL) read-only schema introspection connector (requires ``rad-sdb[mssql]``)."""

from __future__ import annotations

from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.engine import URL

from rad_sdb.core.db_providers import mask_connection_url, validate_database_host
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

_SYSTEM_SCHEMAS = frozenset(
    {
        "sys",
        "information_schema",
        "guest",
        "db_owner",
        "db_accessadmin",
        "db_securityadmin",
        "db_ddladmin",
        "db_backupoperator",
        "db_datareader",
        "db_datawriter",
        "db_denydatareader",
        "db_denydatawriter",
        "udb_meta",
    }
)


class MSSQLConnector:
    """Introspects Microsoft SQL Server using SQLAlchemy 2.x + pyodbc."""

    provider = "mssql"

    def __init__(self, spec: SourceConnectionSpec, secret_resolver: SecretResolver) -> None:
        self._spec = spec
        self._resolver = secret_resolver
        self.provider = spec.provider.lower()
        self._engine: Engine | None = None

    def _get_engine(self) -> Engine:
        if self._engine is not None:
            return self._engine
        try:
            import pyodbc  # noqa: F401
        except ImportError as exc:
            raise ConnectorError(
                'SQL Server driver not installed. Install with: pip install "rad-sdb[mssql]" '
                "and install Microsoft ODBC Driver 17/18 for SQL Server "
                "(macOS: brew install unixodbc msodbcsql18; Ubuntu: apt install msodbcsql18)."
            ) from exc

        host = validate_database_host(self._spec.host or "127.0.0.1")
        password = self._resolver.resolve(self._spec.secret_ref)
        driver = str(self._spec.extra_options.get("odbc_driver") or "ODBC Driver 17 for SQL Server")
        trust_cert = "yes" if self._spec.extra_options.get("trust_server_certificate") is True else "no"
        ssl_mode = str(self._spec.extra_options.get("ssl_mode") or "").strip().lower()
        q: dict[str, str] = {"driver": driver, "TrustServerCertificate": trust_cert}
        if ssl_mode in ("encrypt", "strict", "require", "required"):
            q["Encrypt"] = "yes"
        elif ssl_mode in ("optional", "disable", "disabled"):
            q["Encrypt"] = "no"
        url = URL.create(
            drivername="mssql+pyodbc",
            username=self._spec.username,
            password=password,
            host=host,
            port=self._spec.port or 1433,
            database=self._spec.database_name,
            query=q,
        )
        timeout_s = max(1, min(int(self._spec.extra_options.get("connect_timeout") or 15), 60))
        self._engine = create_engine(url, pool_pre_ping=True, future=True, connect_args={"timeout": timeout_s})
        return self._engine

    def capabilities(self) -> ConnectorCapabilities:
        ver = None
        if self._engine is not None:
            ver = fetch_scalar_version(self._engine, "SELECT @@VERSION")
        return ConnectorCapabilities(
            provider=self.provider,
            schemas=True,
            views=True,
            materialized_views=False,
            check_constraints=True,
            comments=False,
            partial_indexes=True,
            enum_values=False,
            read_only_session_enforced=False,
            server_version=ver,
        )

    def test_connection(self) -> ConnectionTestResult:
        try:
            engine = self._get_engine()
            with engine.connect() as conn:
                ver = conn.execute(text("SELECT @@VERSION")).scalar()
            return ConnectionTestResult(
                ok=True,
                provider=self.provider,
                server_version=str(ver).splitlines()[0] if ver else None,
                read_only_verified=False,
                message="Connected to SQL Server (use a db_datareader account for strict read-only queries).",
            )
        except ConnectorError:
            raise
        except Exception as exc:
            return ConnectionTestResult(
                ok=False,
                provider=self.provider,
                read_only_verified=False,
                message=f"SQL Server connection failed: {mask_connection_url(str(exc))}",
            )

    def compute_live_fingerprint(self) -> LiveSchemaFingerprint:
        engine = self._get_engine()
        with engine.connect() as conn:
            rows = [
                tuple(r)
                for r in conn.execute(
                    text(
                        "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE, IS_NULLABLE "
                        "FROM INFORMATION_SCHEMA.COLUMNS "
                        "WHERE TABLE_SCHEMA NOT IN ('sys', 'INFORMATION_SCHEMA', 'udb_meta') "
                        "AND TABLE_NAME NOT LIKE '\\_udb\\_%' ESCAPE '\\' "
                        "ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION"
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
        allowed = [s for s in all_schemas if s.lower() not in _SYSTEM_SCHEMAS]
        if self._spec.include_schemas:
            allowed = [s for s in allowed if s in self._spec.include_schemas]
        if self._spec.exclude_schemas:
            allowed = [s for s in allowed if s not in self._spec.exclude_schemas]
        return allowed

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
            support_comments=False,
        )

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
