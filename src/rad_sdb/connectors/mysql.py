"""MySQL & MariaDB read-only schema introspection connector (PyMySQL bundled).

Distinguishes MariaDB (including 10.4.x) from MySQL for version reporting,
timeout handling, read-only grant verification, and error classification.
Never executes DDL/DML or creates internal metadata tables in the source database.
"""

from __future__ import annotations

import re

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.engine import URL

from rad_sdb.core.db_providers import (
    build_ssl_connect_args,
    mask_connection_url,
    validate_database_host,
)
from rad_sdb.core.errors import ConnectorError
from rad_sdb.core.secrets import SecretResolver

from .base import (
    ConnectionTestResult,
    ConnectorCapabilities,
    LiveSchemaFingerprint,
    RawColumn,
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


def classify_mysql_error(
    exc: Exception,
    *,
    label: str = "MySQL",
    database_name: str = "",
    username: str = "",
) -> str:
    """Translate PyMySQL/SQLAlchemy errors into actionable, credential-masked messages."""
    raw = mask_connection_url(str(exc))
    low = raw.lower()
    if "1044" in low or "to database " in low:
        safe_db = database_name or "<db>"
        safe_user = username or "<user>"
        return (
            f"{label} database access denied (1044): login succeeded, but '{safe_user}' does not have SELECT "
            f"permission on '{safe_db}'. Run: GRANT SELECT, SHOW VIEW ON `{safe_db}`.* TO '{safe_user}'@'localhost'; "
            f"GRANT SELECT, SHOW VIEW ON `{safe_db}`.* TO '{safe_user}'@'127.0.0.1'; FLUSH PRIVILEGES; "
            f"(Tip: or connect with your passwordless local root account.) Details: {raw}"
        )
    if "1045" in low or "access denied for user" in low:
        return (
            f"{label} invalid credentials (1045): verify username, password, and host grant "
            f"(e.g. 'rad_reader'@'localhost' vs 'rad_reader'@'127.0.0.1'). Details: {raw}"
        )
    if "1049" in low or "unknown database" in low:
        return f"{label} database not found (1049): check Database Name. Details: {raw}"
    if "1142" in low or "1143" in low or "command denied" in low:
        return (
            f"{label} insufficient read permissions (1142/1143): grant SELECT, SHOW VIEW on target database. "
            f"Details: {raw}"
        )
    if "2002" in low or "2003" in low or "can't connect" in low or "connection refused" in low:
        return f"{label} host unreachable or port unavailable: verify server is running and host/port are correct. Details: {raw}"
    if "2013" in low or "timed out" in low or "timeout" in low:
        return f"{label} connection timeout: server did not respond in time. Details: {raw}"
    if "ssl" in low or "tls" in low or "certificate" in low:
        return f"{label} SSL/TLS configuration error: check SSL Mode and CA certificate path. Details: {raw}"
    return f"{label} connection failed: {raw}"


class MySQLConnector:
    """Introspects MySQL / MariaDB using SQLAlchemy 2.x + PyMySQL in read-only mode."""

    provider = "mysql"

    def __init__(self, spec: SourceConnectionSpec, secret_resolver: SecretResolver) -> None:
        self._spec = spec
        self._resolver = secret_resolver
        self.provider = spec.provider.lower()
        self._engine: Engine | None = None

    @property
    def _label(self) -> str:
        return "MariaDB" if self.provider == "mariadb" else "MySQL"

    def _get_engine(self) -> Engine:
        if self._engine is not None:
            return self._engine
        try:
            import pymysql  # noqa: F401
        except ImportError as exc:
            raise ConnectorError(
                f"{self._label} driver (pymysql) not installed. Install with: pip install pymysql"
            ) from exc

        host = validate_database_host(self._spec.host or "127.0.0.1")
        password = self._resolver.resolve(self._spec.secret_ref) or ""
        connect_args = build_ssl_connect_args(self.provider, self._spec.extra_options)
        timeout_s = self._spec.extra_options.get("connect_timeout")
        connect_args["connect_timeout"] = max(1, min(int(timeout_s), 60)) if timeout_s else 15
        url = URL.create(
            drivername="mysql+pymysql",
            username=self._spec.username,
            password=password,
            host=host,
            port=self._spec.port or 3306,
            database=self._spec.database_name,
        )
        engine = create_engine(url, pool_pre_ping=True, future=True, connect_args=connect_args)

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
        """Inspect granted privilege clauses (before ' ON ') so DB names don't trigger false positives.

        Works on both MySQL 5.7/8.x and MariaDB 10.4.x–11.x (handles ``GRANT USAGE ON *.*``
        paired with ``GRANT SELECT ON `db`.*``).
        """
        write_priv_re = re.compile(
            r"\b(?:ALL\s+PRIVILEGES|INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|GRANT\s+OPTION|SUPER|FILE|LOCK\s+TABLES|TRUNCATE|TRIGGER|EVENT|INDEX)\b"
        )
        try:
            with engine.connect() as conn:
                grants = [str(row[0]).upper() for row in conn.execute(text("SHOW GRANTS")).all()]
            for grant in grants:
                priv_part = grant.split(" ON ", 1)[0]
                if write_priv_re.search(priv_part):
                    return False
                if grant.startswith("GRANT `") or (" TO " in grant and " ON " not in grant):
                    # Role grants cannot be proven read-only without expanding roles
                    return False
            return bool(grants)
        except Exception:
            return False

    def test_connection(self) -> ConnectionTestResult:
        try:
            engine = self._get_engine()
            with engine.connect() as conn:
                ver = str(conn.execute(text("SELECT VERSION()")).scalar() or "")
            is_maria = "mariadb" in ver.lower() or self.provider == "mariadb"
            label = "MariaDB" if is_maria else "MySQL"
            ro = self._check_read_only_grants(engine)
            ver_suffix = f" ({ver})" if ver else ""
            return ConnectionTestResult(
                ok=True,
                provider=self.provider,
                server_version=ver or None,
                read_only_verified=ro,
                message=(
                    f"Connected to {label}{ver_suffix} — read-only grants verified. No metadata tables written to source DB."
                    if ro
                    else f"Connected to {label}{ver_suffix} (account has write privileges; scans and AI queries still run in read-only session + AST guard)."
                ),
            )
        except ConnectorError:
            raise
        except Exception as exc:
            return ConnectionTestResult(
                ok=False,
                provider=self.provider,
                read_only_verified=False,
                message=classify_mysql_error(
                    exc,
                    label=self._label,
                    database_name=self._spec.database_name,
                    username=self._spec.username or "",
                ),
            )

    def compute_live_fingerprint(self) -> LiveSchemaFingerprint:
        engine = self._get_engine()
        include_udb = bool(self._spec.extra_options.get("include_udb_tables"))
        with engine.connect() as conn:
            if include_udb:
                sql = (
                    "SELECT table_name, column_name, column_type, is_nullable, column_key "
                    "FROM information_schema.columns "
                    "WHERE table_schema = :db "
                    "ORDER BY table_name, ordinal_position"
                )
            else:
                sql = (
                    "SELECT table_name, column_name, column_type, is_nullable, column_key "
                    "FROM information_schema.columns "
                    "WHERE table_schema = :db "
                    "AND table_name NOT LIKE '\\_udb\\_%' "
                    "ORDER BY table_name, ordinal_position"
                )
            rows = [
                tuple(r)
                for r in conn.execute(
                    text(sql),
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
        include_udb = bool(self._spec.extra_options.get("include_udb_tables"))
        items: list[tuple[str, str]] = []
        for tbl in sorted(inspector.get_table_names(schema=schema_name)):
            if not include_udb and is_internal_metadata_object(tbl, schema_name):
                continue
            items.append((tbl, "table"))
        for view in sorted(inspector.get_view_names(schema=schema_name)):
            if not include_udb and is_internal_metadata_object(view, schema_name):
                continue
            items.append((view, "view"))
        return items

    def _introspect_from_information_schema(
        self, engine: Engine, schema_name: str, object_name: str, object_type: str
    ) -> RawSchemaObject:
        """Fallback for views when read-only user has ``SELECT`` without ``SHOW VIEW``."""
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT column_name, ordinal_position, column_type, is_nullable, column_default, column_comment "
                    "FROM information_schema.columns "
                    "WHERE table_schema = :db AND table_name = :tbl "
                    "ORDER BY ordinal_position"
                ),
                {"db": schema_name, "tbl": object_name},
            ).all()
        cols = [
            RawColumn(
                name=str(r[0]),
                ordinal_position=int(r[1] or idx),
                data_type=str(r[2] or "text"),
                nullable=str(r[3] or "YES").upper() == "YES",
                default_expr=str(r[4]) if r[4] is not None else None,
                is_primary_key=False,
                comment=str(r[5]) if r[5] else None,
            )
            for idx, r in enumerate(rows, start=1)
        ]
        return RawSchemaObject(
            schema_name=schema_name,
            name=object_name,
            object_type=object_type,
            columns=tuple(cols),
        )

    def introspect_object(
        self, schema_name: str, object_name: str, object_type: str
    ) -> RawSchemaObject:
        engine = self._get_engine()
        try:
            return introspect_with_inspector(
                engine,
                schema_name,
                object_name,
                object_type,
                inspect_schema_arg=schema_name,
                support_check_constraints=True,
                support_comments=True,
            )
        except Exception as exc:
            low = str(exc).lower()
            if object_type == "view" and ("show view" in low or "1142" in low):
                return self._introspect_from_information_schema(engine, schema_name, object_name, object_type)
            raise

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
