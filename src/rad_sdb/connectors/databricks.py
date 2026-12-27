"""Databricks SQL & Unity Catalog read-only connector (optional extra: ``rad-sdb[databricks]``).

Supports Personal Access Token (PAT) and OAuth authentication.
"""

from __future__ import annotations

from typing import Any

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
from .common import hash_fingerprint_rows, is_internal_metadata_object

_SYSTEM_SCHEMAS = frozenset({"information_schema"})


class DatabricksConnector:
    """Introspects Databricks SQL warehouses & Unity Catalog via ``databricks-sql-connector``."""

    provider = "databricks"

    def __init__(self, spec: SourceConnectionSpec, secret_resolver: SecretResolver) -> None:
        self._spec = spec
        self._resolver = secret_resolver
        self._conn: Any = None

    def _connect_kwargs(self) -> dict[str, Any]:
        opts = self._spec.extra_options or {}
        server_hostname = str(self._spec.host or opts.get("server_hostname") or "").strip()
        http_path = str(opts.get("http_path") or "").strip()
        if not server_hostname or not http_path:
            raise ConnectorError(
                "Databricks requires 'host' (server_hostname) and extra_options.http_path."
            )
        kwargs: dict[str, Any] = {
            "server_hostname": server_hostname,
            "http_path": http_path,
            "catalog": str(opts.get("catalog") or self._spec.database_name or "main"),
        }
        auth_mode = str(opts.get("auth_mode") or "token").lower()
        secret = self._resolver.resolve(self._spec.secret_ref)
        if auth_mode == "oauth":
            kwargs["auth_type"] = "databricks-oauth"
        elif auth_mode == "token":
            if not secret:
                raise ConnectorError("Databricks token auth requires a secret_ref resolving to a PAT.")
            kwargs["access_token"] = secret
        else:
            raise ConnectorError(
                f"Unsupported Databricks auth_mode '{auth_mode}'. Use 'token' or 'oauth'."
            )
        return kwargs

    def _get_conn(self) -> Any:
        if self._conn is not None:
            return self._conn
        try:
            from databricks import sql as dbsql
        except ImportError as exc:
            raise ConnectorError(
                "Databricks driver not installed. Install with: pip install rad-sdb[databricks]"
            ) from exc
        self._conn = dbsql.connect(**self._connect_kwargs())
        return self._conn

    def capabilities(self) -> ConnectorCapabilities:
        return ConnectorCapabilities(
            provider=self.provider,
            schemas=True,
            views=True,
            materialized_views=True,
            check_constraints=False,
            comments=True,
            partial_indexes=False,
            enum_values=False,
            foreign_keys=True,
            indexes=False,
            read_only_session_enforced=False,
        )

    def test_connection(self) -> ConnectionTestResult:
        try:
            conn = self._get_conn()
            with conn.cursor() as cur:
                cur.execute("SELECT current_version()")
                row = cur.fetchone()
                ver = row[0] if row else None
            return ConnectionTestResult(
                ok=True,
                provider=self.provider,
                server_version=str(ver) if ver else None,
                read_only_verified=False,
                message="Connected to Databricks SQL (use a read-only Unity Catalog grant for least privilege).",
            )
        except ConnectorError:
            raise
        except Exception as exc:
            return ConnectionTestResult(
                ok=False,
                provider=self.provider,
                read_only_verified=False,
                message=f"Databricks connection failed: {exc}",
            )

    def compute_live_fingerprint(self) -> LiveSchemaFingerprint:
        conn = self._get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_schema, table_name, column_name, data_type, is_nullable "
                "FROM information_schema.columns "
                "WHERE table_schema != 'information_schema' "
                "ORDER BY table_schema, table_name, ordinal_position"
            )
            rows = [tuple(r) for r in cur.fetchall()]
        tables = {(str(r[0]), str(r[1])) for r in rows}
        return LiveSchemaFingerprint(
            fingerprint_hash=hash_fingerprint_rows(rows),
            object_count=len(tables),
            column_count=len(rows),
        )

    def list_schemas(self) -> list[str]:
        conn = self._get_conn()
        with conn.cursor() as cur:
            cur.execute("SHOW SCHEMAS")
            all_schemas = sorted(str(r[0]) for r in cur.fetchall())
        allowed = [s for s in all_schemas if s.lower() not in _SYSTEM_SCHEMAS]
        if self._spec.include_schemas:
            allowed = [s for s in allowed if s in self._spec.include_schemas]
        if self._spec.exclude_schemas:
            allowed = [s for s in allowed if s not in self._spec.exclude_schemas]
        return allowed

    def discover_objects(self, schema_name: str) -> list[tuple[str, str]]:
        conn = self._get_conn()
        items: list[tuple[str, str]] = []
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema = ? ORDER BY table_name",
                (schema_name,),
            )
            for name, ttype in cur.fetchall():
                sname = str(name)
                if is_internal_metadata_object(sname, schema_name):
                    continue
                kind = "view" if "VIEW" in str(ttype).upper() else "table"
                items.append((sname, kind))
        return items

    def introspect_object(
        self, schema_name: str, object_name: str, object_type: str
    ) -> RawSchemaObject:
        conn = self._get_conn()
        cols: list[RawColumn] = []
        with conn.cursor() as cur:
            cur.execute(
                "SELECT column_name, ordinal_position, data_type, is_nullable, column_default, comment "
                "FROM information_schema.columns "
                "WHERE table_schema = ? AND table_name = ? "
                "ORDER BY ordinal_position",
                (schema_name, object_name),
            )
            for r in cur.fetchall():
                cols.append(
                    RawColumn(
                        name=str(r[0]),
                        ordinal_position=int(r[1]),
                        data_type=str(r[2]),
                        nullable=str(r[3]).upper() == "YES",
                        default_expr=str(r[4]) if r[4] is not None else None,
                        comment=str(r[5]) if r[5] else None,
                    )
                )
        return RawSchemaObject(
            schema_name=schema_name,
            name=object_name,
            object_type=object_type,
            columns=tuple(cols),
        )

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None
