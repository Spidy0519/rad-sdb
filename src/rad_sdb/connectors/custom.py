"""Unified read-only SQLAlchemy connector for Custom DB connections.

Handles user-specified SQLAlchemy dialects (URL or manual config) in strict read-only
mode without creating any ``_udb_*`` metadata tables in the source database.
Credentials are resolved via ``SecretResolver`` and always masked in error messages.
"""

from __future__ import annotations

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.engine import URL

from rad_sdb.core.db_providers import (
    ALLOWED_CUSTOM_DIALECTS,
    build_ssl_connect_args,
    is_driver_installed,
    mask_connection_url,
    validate_database_host,
)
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
    {"information_schema", "pg_catalog", "mysql", "performance_schema", "sys", "udb_meta"}
)


def _resolve_dialect(spec: SourceConnectionSpec) -> tuple[str, str, str, int | None]:
    raw_d = str(spec.extra_options.get("dialect") or "").strip().lower()
    entry = ALLOWED_CUSTOM_DIALECTS.get(raw_d)
    if entry is None:
        supported = ", ".join(sorted({"postgresql+psycopg", "mysql+pymysql", "mariadb", "mssql+pyodbc", "oracle+oracledb", "sqlite", "duckdb", "clickhouse", "trino", "presto"}))
        raise ConnectorError(
            f"Custom DB requires a supported dialect (got '{raw_d or 'empty'}'). Supported examples: {supported}."
        )
    return entry


class CustomDBConnector:
    """Introspects a Custom DB connection strictly in read-only mode via SQLAlchemy."""

    provider = "custom"

    def __init__(self, spec: SourceConnectionSpec, secret_resolver: SecretResolver) -> None:
        self._spec = spec
        self._resolver = secret_resolver
        self._engine: Engine | None = None

    def _get_engine(self) -> Engine:
        if self._engine is not None:
            return self._engine
        drivername, family, driver_mod, default_port = _resolve_dialect(self._spec)
        if not is_driver_installed(driver_mod):
            raise ConnectorError(
                f"Required driver '{driver_mod}' for dialect '{drivername}' is not installed. "
                f"Install it in your Python environment (e.g. pip install {driver_mod})."
            )

        opts = self._spec.extra_options or {}
        if family in ("sqlite", "duckdb"):
            url = URL.create(drivername=drivername, database=self._spec.database_name)
            cargs: dict[str, object] = {"read_only": True} if family == "duckdb" else {}
            engine = create_engine(url, future=True, connect_args=cargs)
        else:
            host = validate_database_host(self._spec.host or "127.0.0.1")
            password = self._resolver.resolve(self._spec.secret_ref)
            q_extra = opts.get("query_params")
            query_map = {str(k): str(v) for k, v in q_extra.items()} if isinstance(q_extra, dict) else {}
            url = URL.create(
                drivername=drivername,
                username=self._spec.username,
                password=password,
                host=host,
                port=self._spec.port or default_port,
                database=self._spec.database_name,
                query=query_map,
            )
            cargs = build_ssl_connect_args(family, opts)
            timeout_s = max(1, min(int(opts.get("connect_timeout") or 15), 60))
            if family in ("mysql", "mariadb", "postgres"):
                cargs["connect_timeout"] = timeout_s
            engine = create_engine(url, pool_pre_ping=True, future=True, connect_args=cargs)

        if family in ("mysql", "mariadb"):
            @event.listens_for(engine, "connect")
            def _ro_mysql(dbapi_conn, _rec) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("SET SESSION TRANSACTION READ ONLY")
                cur.close()
        elif family == "postgres":
            @event.listens_for(engine, "connect")
            def _ro_pg(dbapi_conn, _rec) -> None:
                with dbapi_conn.cursor() as cur:
                    cur.execute("SET default_transaction_read_only = on")

        self._engine = engine
        return engine

    def capabilities(self) -> ConnectorCapabilities:
        ver = None
        if self._engine is not None:
            ver = fetch_scalar_version(self._engine, "SELECT 1")
        return ConnectorCapabilities(
            provider=self.provider,
            schemas=True,
            views=True,
            materialized_views=False,
            check_constraints=False,
            comments=False,
            partial_indexes=False,
            enum_values=False,
            read_only_session_enforced=False,
            server_version=ver,
        )

    def test_connection(self) -> ConnectionTestResult:
        try:
            drivername, _fam, _mod, _port = _resolve_dialect(self._spec)
            engine = self._get_engine()
            with engine.connect() as conn:
                conn.execute(text("SELECT 1")).scalar()
            return ConnectionTestResult(
                ok=True,
                provider=self.provider,
                server_version=drivername,
                read_only_verified=False,
                message=(
                    f"Connected to Custom DB ({drivername}). No metadata tables written to source DB; "
                    "AI queries run through the read-only AST guard."
                ),
            )
        except ConnectorError:
            raise
        except Exception as exc:
            return ConnectionTestResult(
                ok=False,
                provider=self.provider,
                read_only_verified=False,
                message=f"Custom DB connection failed: {mask_connection_url(str(exc))}",
            )

    def compute_live_fingerprint(self) -> LiveSchemaFingerprint:
        engine = self._get_engine()
        inspector = inspect(engine)
        rows: list[tuple[object, ...]] = []
        obj_count = 0
        col_count = 0
        for schema in self.list_schemas():
            for name, _kind in self.discover_objects(schema):
                obj_count += 1
                try:
                    cols = inspector.get_columns(name, schema=schema)
                except Exception:
                    cols = []
                for col in cols:
                    col_count += 1
                    rows.append((schema, name, col.get("name"), str(col.get("type"))))
        return LiveSchemaFingerprint(
            fingerprint_hash=hash_fingerprint_rows(rows),
            object_count=obj_count,
            column_count=col_count,
        )

    def list_schemas(self) -> list[str]:
        if self._spec.include_schemas:
            return sorted(s for s in self._spec.include_schemas if s not in self._spec.exclude_schemas)
        engine = self._get_engine()
        inspector = inspect(engine)
        try:
            names = sorted(inspector.get_schema_names())
        except Exception:
            return [self._spec.database_name]
        allowed = [s for s in names if s.lower() not in _SYSTEM_SCHEMAS and s not in self._spec.exclude_schemas]
        return allowed or [self._spec.database_name]

    def discover_objects(self, schema_name: str) -> list[tuple[str, str]]:
        engine = self._get_engine()
        inspector = inspect(engine)
        use_schema = None if schema_name == self._spec.database_name and engine.dialect.name == "sqlite" else schema_name
        items: list[tuple[str, str]] = []
        for tbl in sorted(inspector.get_table_names(schema=use_schema)):
            if is_internal_metadata_object(tbl, schema_name):
                continue
            items.append((tbl, "table"))
        for view in sorted(inspector.get_view_names(schema=use_schema)):
            if is_internal_metadata_object(view, schema_name):
                continue
            items.append((view, "view"))
        return items

    def introspect_object(
        self, schema_name: str, object_name: str, object_type: str
    ) -> RawSchemaObject:
        engine = self._get_engine()
        use_schema = None if schema_name == self._spec.database_name and engine.dialect.name == "sqlite" else schema_name
        return introspect_with_inspector(
            engine,
            schema_name,
            object_name,
            object_type,
            inspect_schema_arg=use_schema,
            support_check_constraints=False,
            support_comments=False,
        )

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
