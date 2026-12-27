"""Snowflake read-only metadata connector (optional extra: ``rad-sdb[snowflake]``).

Supports key-pair authentication (recommended) and OAuth access tokens.
"""

from __future__ import annotations

from pathlib import Path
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

_SYSTEM_SCHEMAS = frozenset({"INFORMATION_SCHEMA"})


class SnowflakeConnector:
    """Introspects Snowflake databases/schemas via ``snowflake-connector-python``."""

    provider = "snowflake"

    def __init__(self, spec: SourceConnectionSpec, secret_resolver: SecretResolver) -> None:
        self._spec = spec
        self._resolver = secret_resolver
        self._conn: Any = None

    def _connect_kwargs(self) -> dict[str, Any]:
        opts = self._spec.extra_options or {}
        account = str(opts.get("account") or self._spec.host or "").strip()
        if not account:
            raise ConnectorError("Snowflake requires 'account' (or host) to be specified.")
        kwargs: dict[str, Any] = {
            "account": account,
            "user": self._spec.username or "",
            "database": self._spec.database_name,
        }
        if opts.get("warehouse"):
            kwargs["warehouse"] = str(opts["warehouse"])
        if opts.get("role"):
            kwargs["role"] = str(opts["role"])

        auth_mode = str(opts.get("auth_mode") or "key_pair").lower()
        secret = self._resolver.resolve(self._spec.secret_ref)
        if auth_mode == "oauth":
            kwargs["authenticator"] = "oauth"
            if secret:
                kwargs["token"] = secret
        elif auth_mode == "key_pair":
            key_path = str(opts.get("private_key_path") or "").strip()
            if key_path:
                from cryptography.hazmat.primitives import serialization

                p_bytes = Path(key_path).expanduser().read_bytes()
                passphrase = secret.encode("utf-8") if secret else None
                pk = serialization.load_pem_private_key(p_bytes, password=passphrase)
                kwargs["private_key"] = pk.private_bytes(
                    encoding=serialization.Encoding.DER,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            elif secret:
                kwargs["password"] = secret
        else:
            raise ConnectorError(
                f"Unsupported Snowflake auth_mode '{auth_mode}'. Use 'key_pair' or 'oauth'."
            )
        return kwargs

    def _get_conn(self) -> Any:
        if self._conn is not None:
            return self._conn
        try:
            import snowflake.connector
        except ImportError as exc:
            raise ConnectorError(
                "Snowflake driver not installed. Install with: pip install rad-sdb[snowflake]"
            ) from exc
        self._conn = snowflake.connector.connect(**self._connect_kwargs())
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
            cur = conn.cursor()
            try:
                cur.execute("SELECT CURRENT_VERSION()")
                ver = cur.fetchone()[0]
            finally:
                cur.close()
            return ConnectionTestResult(
                ok=True,
                provider=self.provider,
                server_version=str(ver) if ver else None,
                read_only_verified=False,
                message="Connected to Snowflake (use a read-only role for strict least privilege).",
            )
        except ConnectorError:
            raise
        except Exception as exc:
            return ConnectionTestResult(
                ok=False,
                provider=self.provider,
                read_only_verified=False,
                message=f"Snowflake connection failed: {exc}",
            )

    def compute_live_fingerprint(self) -> LiveSchemaFingerprint:
        conn = self._get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT table_schema, table_name, column_name, data_type, is_nullable "
                "FROM information_schema.columns "
                "WHERE table_schema != 'INFORMATION_SCHEMA' "
                "ORDER BY table_schema, table_name, ordinal_position"
            )
            rows = [tuple(r) for r in cur.fetchall()]
        finally:
            cur.close()
        tables = {(str(r[0]), str(r[1])) for r in rows}
        return LiveSchemaFingerprint(
            fingerprint_hash=hash_fingerprint_rows(rows),
            object_count=len(tables),
            column_count=len(rows),
        )

    def list_schemas(self) -> list[str]:
        conn = self._get_conn()
        cur = conn.cursor()
        try:
            cur.execute("SHOW SCHEMAS")
            all_schemas = sorted(str(r[1]) for r in cur.fetchall())
        finally:
            cur.close()
        allowed = [s for s in all_schemas if s.upper() not in _SYSTEM_SCHEMAS]
        if self._spec.include_schemas:
            allowed = [s for s in allowed if s in self._spec.include_schemas]
        if self._spec.exclude_schemas:
            allowed = [s for s in allowed if s not in self._spec.exclude_schemas]
        return allowed

    def discover_objects(self, schema_name: str) -> list[tuple[str, str]]:
        conn = self._get_conn()
        cur = conn.cursor()
        items: list[tuple[str, str]] = []
        try:
            cur.execute(
                "SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema = %s ORDER BY table_name",
                (schema_name,),
            )
            for name, ttype in cur.fetchall():
                sname = str(name)
                if is_internal_metadata_object(sname, schema_name):
                    continue
                kind = "view" if "VIEW" in str(ttype).upper() else "table"
                items.append((sname, kind))
        finally:
            cur.close()
        return items

    def introspect_object(
        self, schema_name: str, object_name: str, object_type: str
    ) -> RawSchemaObject:
        conn = self._get_conn()
        cur = conn.cursor()
        cols: list[RawColumn] = []
        try:
            cur.execute(
                "SELECT column_name, ordinal_position, data_type, is_nullable, column_default, comment "
                "FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s "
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
        finally:
            cur.close()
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
