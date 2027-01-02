"""Read-only SQL & MongoDB execution with strict row cap and zero raw-row persistence."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import URL

from rad_sdb.core.config import get_settings
from rad_sdb.core.db_providers import (
    ALLOWED_CUSTOM_DIALECTS,
    build_ssl_connect_args,
    get_provider_spec,
    resolve_engine_family,
    validate_database_host,
)
from rad_sdb.core.errors import ReadOnlyViolationError
from rad_sdb.core.secrets import DefaultSecretResolver
from rad_sdb.metadata.models import DataSource

from .cancel import GLOBAL_QUERY_REGISTRY
from .mongo_guard import execute_read_only_mongo_query


def execute_read_only_query(
    source: DataSource,
    sql: str,
    *,
    max_rows: int = 200,
    timeout_seconds: float = 15.0,
    allowed_file_dir: str | Path | None = None,
    query_id: str | None = None,
    secret_vault: object | None = None,
) -> tuple[tuple[str, ...], tuple[dict[str, Any], ...]]:
    """Execute a validated read-only query on an allowed provider with timeout & cancel."""
    timeout_s = max(1.0, min(float(timeout_seconds), 120.0))
    timeout_ms = int(timeout_s * 1000)
    handle = GLOBAL_QUERY_REGISTRY.register(query_id) if query_id else None
    family = resolve_engine_family(source.provider.value, source.extra_options)
    pspec = get_provider_spec(source.provider.value)

    if family == "mongodb":
        try:
            payload = json.loads(sql)
        except json.JSONDecodeError as exc:
            if query_id is not None:
                GLOBAL_QUERY_REGISTRY.finish(query_id)
            raise ReadOnlyViolationError(
                f"MongoDB requires a validated JSON read-only query object: {exc}"
            ) from exc
        try:
            return execute_read_only_mongo_query(
                source,
                payload,
                max_rows=max_rows,
                timeout_seconds=timeout_s,
                allowed_file_dir=allowed_file_dir,
                secret_vault=secret_vault,
            )
        finally:
            if query_id is not None:
                GLOBAL_QUERY_REGISTRY.finish(query_id)

    # Internal test-fixture adapter only (not exposed in PROVIDER_SPECS / API catalog / UI)
    if family == "sqlite":
        path = Path(source.database_name).expanduser().resolve()
        encoded = quote(path.as_posix(), safe="/:")
        ro_uri = f"file:{encoded}?mode=ro" if encoded.startswith("/") else f"file:///{encoded}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=min(timeout_s, 10.0), check_same_thread=False)
        deadline = time.monotonic() + timeout_s
        if handle is not None and query_id is not None:
            GLOBAL_QUERY_REGISTRY.set_callback(query_id, conn.interrupt)
        conn.set_progress_handler(
            lambda: 1 if (time.monotonic() > deadline or (handle is not None and handle.cancelled.is_set())) else 0,
            1000,
        )
        try:
            conn.execute("PRAGMA query_only=ON")
            cur = conn.execute(sql)
            cols = tuple(d[0] for d in (cur.description or ()))
            fetched = cur.fetchmany(max_rows)
            rows = tuple(dict(zip(cols, r, strict=False)) for r in fetched)
            return cols, rows
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc).lower():
                if handle is not None and handle.cancelled.is_set():
                    raise RuntimeError("SQLite read-only query was cancelled.") from exc
                raise TimeoutError(f"SQLite read-only query exceeded {timeout_s:.1f}s timeout.") from exc
            raise
        finally:
            if query_id is not None:
                GLOBAL_QUERY_REGISTRY.finish(query_id)
            conn.close()

    if family in ("snowflake", "databricks"):
        base_dir = allowed_file_dir if allowed_file_dir is not None else get_settings().secret_files_dir
        resolver = DefaultSecretResolver(allowed_file_dir=base_dir, vault=secret_vault)
        opts = dict(source.extra_options or {})
        secret = resolver.resolve(source.secret_ref)
        conn_obj: Any = None
        if family == "snowflake":
            try:
                import snowflake.connector
            except ImportError as exc:
                raise ReadOnlyViolationError(
                    'Snowflake driver not installed. Install with: pip install "rad-sdb[snowflake]"'
                ) from exc
            account = str(opts.get("account") or source.host or "").strip()
            kwargs: dict[str, Any] = {
                "account": account,
                "user": source.username or "",
                "database": source.database_name,
            }
            if opts.get("warehouse"):
                kwargs["warehouse"] = str(opts["warehouse"])
            if opts.get("role"):
                kwargs["role"] = str(opts["role"])
            auth_mode = str(opts.get("auth_mode") or "key_pair").lower()
            if auth_mode == "oauth":
                kwargs["authenticator"] = "oauth"
                if secret:
                    kwargs["token"] = secret
            elif opts.get("private_key_path"):
                from cryptography.hazmat.primitives import serialization

                p_bytes = Path(str(opts["private_key_path"])).expanduser().read_bytes()
                pk = serialization.load_pem_private_key(
                    p_bytes, password=secret.encode("utf-8") if secret else None
                )
                kwargs["private_key"] = pk.private_bytes(
                    encoding=serialization.Encoding.DER,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            elif secret:
                kwargs["password"] = secret
            conn_obj = snowflake.connector.connect(**kwargs)
        else:
            try:
                from databricks import sql as dbsql
            except ImportError as exc:
                raise ReadOnlyViolationError(
                    'Databricks driver not installed. Install with: pip install "rad-sdb[databricks]"'
                ) from exc
            dbx_kwargs: dict[str, Any] = {
                "server_hostname": str(source.host or opts.get("server_hostname") or "").strip(),
                "http_path": str(opts.get("http_path") or "").strip(),
                "catalog": str(opts.get("catalog") or source.database_name or "main"),
            }
            if str(opts.get("auth_mode") or "token").lower() == "oauth":
                dbx_kwargs["auth_type"] = "databricks-oauth"
            elif secret:
                dbx_kwargs["access_token"] = secret
            conn_obj = dbsql.connect(**dbx_kwargs)
        try:
            cur = conn_obj.cursor()
            if handle is not None and query_id is not None:
                def _cancel_cloud() -> None:
                    with contextlib.suppress(Exception):
                        cur.cancel()
                GLOBAL_QUERY_REGISTRY.set_callback(query_id, _cancel_cloud)
            try:
                cur.execute(sql)
                cols = tuple(str(d[0]) for d in (cur.description or ()))
                fetched = cur.fetchmany(max_rows)
                rows = tuple(dict(zip(cols, r, strict=False)) for r in fetched)
                return cols, rows
            finally:
                with contextlib.suppress(Exception):
                    cur.close()
        finally:
            if query_id is not None:
                GLOBAL_QUERY_REGISTRY.finish(query_id)
            with contextlib.suppress(Exception):
                conn_obj.close()

    base_dir = allowed_file_dir if allowed_file_dir is not None else get_settings().secret_files_dir
    resolver = DefaultSecretResolver(allowed_file_dir=base_dir, vault=secret_vault)
    password = resolver.resolve(source.secret_ref)
    safe_host = validate_database_host(source.host or "127.0.0.1")

    if family in ("mysql", "mariadb"):
        url = URL.create(
            drivername="mysql+pymysql",
            username=source.username,
            password=password,
            host=safe_host,
            port=source.port or (pspec.default_port if pspec else 3306) or 3306,
            database=source.database_name,
        )
        cargs = build_ssl_connect_args(family, source.extra_options)
        cargs.update({"connect_timeout": min(int(timeout_s), 10), "read_timeout": int(timeout_s)})
        engine = create_engine(url, pool_pre_ping=True, future=True, connect_args=cargs)

        is_mariadb = family == "mariadb"

        @event.listens_for(engine, "connect")
        def _mysql_ro(dbapi_conn: Any, _rec: Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            if is_mariadb:
                with contextlib.suppress(Exception):
                    cur.execute(f"SET SESSION max_statement_time = {timeout_s:.2f}")
            else:
                try:
                    cur.execute(f"SET SESSION max_execution_time = {timeout_ms}")
                except Exception:
                    with contextlib.suppress(Exception):
                        cur.execute(f"SET SESSION max_statement_time = {timeout_s:.2f}")
            cur.close()
    elif family == "mssql":
        driver = str(source.extra_options.get("odbc_driver") or "ODBC Driver 17 for SQL Server")
        trust_cert = "yes" if source.extra_options.get("trust_server_certificate") is True else "no"
        q_ms: dict[str, str] = {"driver": driver, "TrustServerCertificate": trust_cert}
        ssl_mode = str(source.extra_options.get("ssl_mode") or "").strip().lower()
        if ssl_mode in ("encrypt", "strict", "require", "required"):
            q_ms["Encrypt"] = "yes"
        url = URL.create(
            drivername="mssql+pyodbc",
            username=source.username,
            password=password,
            host=safe_host,
            port=source.port or (pspec.default_port if pspec else 1433) or 1433,
            database=source.database_name,
            query=q_ms,
        )
        engine = create_engine(
            url,
            pool_pre_ping=True,
            future=True,
            connect_args={"timeout": min(int(timeout_s), 30)},
        )
    elif source.provider.value == "custom":
        raw_d = str(source.extra_options.get("dialect") or "").strip().lower()
        entry = ALLOWED_CUSTOM_DIALECTS.get(raw_d)
        if entry is None:
            raise ReadOnlyViolationError(
                f"Unsupported Custom DB dialect '{raw_d}'.",
                details={"provider": "custom"},
            )
        drivername, custom_fam, _mod, def_port = entry
        q_extra = source.extra_options.get("query_params")
        query_map = {str(k): str(v) for k, v in q_extra.items()} if isinstance(q_extra, dict) else {}
        cargs = build_ssl_connect_args(custom_fam, source.extra_options)
        if custom_fam in ("mysql", "mariadb", "postgres"):
            cargs["connect_timeout"] = min(int(timeout_s), 10)
        url = (
            URL.create(drivername=drivername, database=source.database_name)
            if custom_fam in ("sqlite", "duckdb")
            else URL.create(
                drivername=drivername,
                username=source.username,
                password=password,
                host=safe_host if source.host else None,
                port=source.port or def_port,
                database=source.database_name,
                query=query_map,
            )
        )
        engine = create_engine(url, pool_pre_ping=True, future=True, connect_args=cargs)
        if custom_fam in ("mysql", "mariadb"):
            @event.listens_for(engine, "connect")
            def _custom_mysql_ro(dbapi_conn: Any, _rec: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("SET SESSION TRANSACTION READ ONLY")
                cur.close()
        elif custom_fam == "postgres":
            @event.listens_for(engine, "connect")
            def _custom_pg_ro(dbapi_conn: Any, _rec: Any) -> None:
                with dbapi_conn.cursor() as cur:
                    cur.execute("SET default_transaction_read_only = on")
                    cur.execute(f"SET statement_timeout = {timeout_ms}")
    else:
        raise ReadOnlyViolationError(
            f"Unsupported provider '{source.provider.value}'. Allowed: mysql, mariadb, mongodb, mssql, snowflake, databricks, custom.",
            details={"provider": source.provider.value},
        )

    try:
        with engine.connect() as sa_conn:
            if handle is not None and query_id is not None:
                def _cancel_db() -> None:
                    with contextlib.suppress(Exception):
                        sa_conn.connection.driver_connection.cancel()  # type: ignore[union-attr]
                GLOBAL_QUERY_REGISTRY.set_callback(query_id, _cancel_db)
            res = sa_conn.execute(text(sql))
            col_names = list(res.keys())  # noqa: SIM118
            cols = tuple(str(k) for k in col_names)
            sa_rows = res.fetchmany(max_rows)
            rows = tuple(dict(zip(cols, r, strict=False)) for r in sa_rows)
            return cols, rows
    finally:
        if query_id is not None:
            GLOBAL_QUERY_REGISTRY.finish(query_id)
        engine.dispose()
