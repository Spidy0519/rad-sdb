"""Unified database provider allowlist, capability matrix, URI parser, masking & SSRF guards.

RAD-SDB supports ONLY these seven user-facing database providers:
  1. mysql       (MySQL)
  2. mariadb     (MariaDB)
  3. mongodb     (MongoDB — native PyMongo, NOT SQLAlchemy)
  4. mssql       (Microsoft SQL Server)
  5. snowflake   (Snowflake)
  6. databricks  (Databricks SQL Warehouse / Unity Catalog)
  7. custom      (Custom DB — URL or manual SQLAlchemy dialect)

All internal RAD-SDB metadata is stored separately in RAD-SDB's own local metadata
database (``UDB_STORAGE_MODE=separate``). Connected source databases are never modified.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import re
import socket
from enum import StrEnum
from typing import Any
from urllib.parse import parse_qsl, quote_plus, unquote, urlparse

from pydantic import BaseModel, Field

_PASSWORD_IN_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://[^:/@?#\s]+:)([^@?#\s]*)(@)")


class ProviderCategory(StrEnum):
    RELATIONAL = "relational"
    DOCUMENT = "document"
    WAREHOUSE = "warehouse"
    CUSTOM = "custom"


class SupportStatus(StrEnum):
    FULLY_SUPPORTED = "fully_supported"
    PARTIALLY_SUPPORTED = "partially_supported"
    EXPERIMENTAL = "experimental"
    NOT_SUPPORTED = "not_supported"


SUPPORT_LABELS: dict[SupportStatus, str] = {
    SupportStatus.FULLY_SUPPORTED: "Fully Supported",
    SupportStatus.PARTIALLY_SUPPORTED: "Partially Supported",
    SupportStatus.EXPERIMENTAL: "Experimental",
    SupportStatus.NOT_SUPPORTED: "Not Supported",
}

CATEGORY_LABELS: dict[ProviderCategory, str] = {
    ProviderCategory.RELATIONAL: "Relational SQL",
    ProviderCategory.DOCUMENT: "Document Database",
    ProviderCategory.WAREHOUSE: "Cloud Data Warehouse",
    ProviderCategory.CUSTOM: "Custom DB",
}

# Allowed SQLAlchemy dialects for Custom DB connections (blocks file://, http://, etc.)
ALLOWED_CUSTOM_DIALECTS: dict[str, tuple[str, str, str, int | None]] = {
    # dialect_key -> (sqlalchemy_drivername, engine_family, driver_module, default_port)
    "mysql": ("mysql+pymysql", "mysql", "pymysql", 3306),
    "mysql+pymysql": ("mysql+pymysql", "mysql", "pymysql", 3306),
    "mariadb": ("mysql+pymysql", "mariadb", "pymysql", 3306),
    "mariadb+pymysql": ("mysql+pymysql", "mariadb", "pymysql", 3306),
    "mssql": ("mssql+pyodbc", "mssql", "pyodbc", 1433),
    "mssql+pyodbc": ("mssql+pyodbc", "mssql", "pyodbc", 1433),
    "postgres": ("postgresql+psycopg", "postgres", "psycopg", 5432),
    "postgresql": ("postgresql+psycopg", "postgres", "psycopg", 5432),
    "postgresql+psycopg": ("postgresql+psycopg", "postgres", "psycopg", 5432),
    "postgresql+psycopg2": ("postgresql+psycopg2", "postgres", "psycopg2", 5432),
    "oracle": ("oracle+oracledb", "oracle", "oracledb", 1521),
    "oracle+oracledb": ("oracle+oracledb", "oracle", "oracledb", 1521),
    "sqlite": ("sqlite", "sqlite", "sqlite3", None),
    "duckdb": ("duckdb", "duckdb", "duckdb", None),
    "clickhouse": ("clickhousedb+connect", "clickhouse", "clickhouse_connect", 8443),
    "trino": ("trino", "trino", "trino", 443),
    "presto": ("presto", "presto", "pyhive", 443),
}

# Maps SQL engine families / providers to SQLGlot AST dialects.
# "sqlite" is kept strictly for internal test fixtures (never exposed in UI/catalog).
ENGINE_SQLGLOT_DIALECT: dict[str, str] = {
    "mysql": "mysql",
    "mariadb": "mysql",
    "mssql": "tsql",
    "snowflake": "snowflake",
    "databricks": "databricks",
    "postgres": "postgres",
    "oracle": "oracle",
    "duckdb": "duckdb",
    "clickhouse": "clickhouse",
    "trino": "trino",
    "presto": "presto",
    "sqlite": "sqlite",
}

_SSL_MODES_MYSQL = ("disabled", "preferred", "required", "verify_ca", "verify_identity")
_SSL_MODES_MSSQL = ("encrypt", "strict", "optional")
_SSL_MODES_MONGO = ("disabled", "required", "verify_ca")
_SSL_MODES_CUSTOM = ("", "disable", "prefer", "require", "verify-ca", "verify-full", "disabled", "preferred", "required", "verify_identity", "encrypt")

ALLOWED_PROVIDER_IDS: tuple[str, ...] = (
    "mysql",
    "mariadb",
    "mongodb",
    "mssql",
    "snowflake",
    "databricks",
    "custom",
)


class ProviderSpec(BaseModel, frozen=True):
    """Canonical specification for an allowed database provider."""

    id: str
    display_name: str
    short_desc: str
    category: ProviderCategory
    engine_family: str
    dialect: str
    driver_module: str
    driver_package: str
    install_extra: str = ""
    default_port: int | None = None
    default_username: str = ""
    default_ssl_mode: str = ""
    ssl_modes: tuple[str, ...] = ()
    ssl_supported: bool = True
    auth_methods: tuple[str, ...] = ("password",)
    support_status: SupportStatus = SupportStatus.FULLY_SUPPORTED
    supported_versions: str = ""
    metadata_storage: str = "separate_local"
    read_only_mode: str = "session_enforced"
    sqlglot_dialect: str = "mysql"
    selectable_engines: tuple[str, ...] = ()
    is_local: bool = False
    is_document_db: bool = False
    icon_key: str = ""
    placeholder_host: str = "127.0.0.1"
    placeholder_db: str = "app_db"
    secret_ref_default: str = "none://"
    limitations: str = ""
    doc_section: str = ""
    capabilities: dict[str, bool] = Field(default_factory=dict)


PROVIDER_SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        id="mysql",
        display_name="MySQL",
        short_desc="MySQL 5.7 / 8.x (PyMySQL)",
        category=ProviderCategory.RELATIONAL,
        engine_family="mysql",
        dialect="mysql+pymysql",
        driver_module="pymysql",
        driver_package="pymysql",
        install_extra="",
        default_port=3306,
        default_username="rad_reader",
        default_ssl_mode="preferred",
        ssl_modes=_SSL_MODES_MYSQL,
        support_status=SupportStatus.FULLY_SUPPORTED,
        supported_versions="MySQL 5.7, 8.0, 8.4",
        metadata_storage="separate_local",
        read_only_mode="SET SESSION TRANSACTION READ ONLY",
        sqlglot_dialect="mysql",
        icon_key="mysql",
        placeholder_host="127.0.0.1",
        placeholder_db="my_database",
        secret_ref_default="none://",
        doc_section="mysql",
        capabilities={
            "schemas": True,
            "views": True,
            "foreign_keys": True,
            "indexes": True,
            "comments": True,
            "enum_values": True,
        },
    ),
    ProviderSpec(
        id="mariadb",
        display_name="MariaDB",
        short_desc="MariaDB 10.4–11.x (PyMySQL)",
        category=ProviderCategory.RELATIONAL,
        engine_family="mariadb",
        dialect="mysql+pymysql",
        driver_module="pymysql",
        driver_package="pymysql",
        install_extra="",
        default_port=3306,
        default_username="rad_reader",
        default_ssl_mode="disabled",
        ssl_modes=_SSL_MODES_MYSQL,
        support_status=SupportStatus.FULLY_SUPPORTED,
        supported_versions="MariaDB 10.4–11.x",
        metadata_storage="separate_local",
        read_only_mode="SET SESSION TRANSACTION READ ONLY + max_statement_time",
        sqlglot_dialect="mysql",
        icon_key="mariadb",
        placeholder_host="127.0.0.1",
        placeholder_db="simple_chat",
        secret_ref_default="none://",
        doc_section="mariadb",
        capabilities={
            "schemas": True,
            "views": True,
            "foreign_keys": True,
            "indexes": True,
            "comments": True,
            "enum_values": True,
        },
    ),
    ProviderSpec(
        id="mongodb",
        display_name="MongoDB",
        short_desc="Native PyMongo document DB",
        category=ProviderCategory.DOCUMENT,
        engine_family="mongodb",
        dialect="mongodb",
        driver_module="pymongo",
        driver_package="pymongo",
        install_extra="mongodb",
        default_port=27017,
        default_username="",
        default_ssl_mode="disabled",
        ssl_modes=_SSL_MODES_MONGO,
        auth_methods=("password", "none"),
        support_status=SupportStatus.PARTIALLY_SUPPORTED,
        supported_versions="MongoDB 5.0–8.x",
        metadata_storage="separate_local",
        read_only_mode="Mongo read-only guard (find/aggregate/count/distinct)",
        sqlglot_dialect="mongodb",
        is_document_db=True,
        icon_key="mongodb",
        placeholder_host="127.0.0.1",
        placeholder_db="app_db",
        secret_ref_default="none://",
        limitations='Requires optional extra: pip install "rad-sdb[mongodb]". Schema is inferred via bounded document sampling.',
        doc_section="mongodb",
        capabilities={
            "schemas": True,
            "views": False,
            "foreign_keys": False,
            "indexes": True,
            "nested_documents": True,
        },
    ),
    ProviderSpec(
        id="mssql",
        display_name="Microsoft SQL Server",
        short_desc="MSSQL / T-SQL (pyodbc)",
        category=ProviderCategory.RELATIONAL,
        engine_family="mssql",
        dialect="mssql+pyodbc",
        driver_module="pyodbc",
        driver_package="pyodbc",
        install_extra="mssql",
        default_port=1433,
        default_username="readonly_user",
        default_ssl_mode="encrypt",
        ssl_modes=_SSL_MODES_MSSQL,
        auth_methods=("password", "windows"),
        support_status=SupportStatus.PARTIALLY_SUPPORTED,
        supported_versions="SQL Server 2017–2022",
        metadata_storage="separate_local",
        read_only_mode="AST guard + db_datareader recommended",
        sqlglot_dialect="tsql",
        icon_key="mssql",
        placeholder_host="127.0.0.1",
        placeholder_db="master",
        secret_ref_default="env://MSSQL_PASSWORD",
        limitations='Requires OS-level Microsoft ODBC Driver 17/18 and pip install "rad-sdb[mssql]".',
        doc_section="mssql",
        capabilities={
            "schemas": True,
            "views": True,
            "foreign_keys": True,
            "indexes": True,
            "check_constraints": True,
        },
    ),
    ProviderSpec(
        id="snowflake",
        display_name="Snowflake",
        short_desc="Key-pair or OAuth (read-only)",
        category=ProviderCategory.WAREHOUSE,
        engine_family="snowflake",
        dialect="snowflake",
        driver_module="snowflake",
        driver_package="snowflake-connector-python",
        install_extra="snowflake",
        default_port=None,
        auth_methods=("key_pair", "oauth"),
        support_status=SupportStatus.PARTIALLY_SUPPORTED,
        supported_versions="Snowflake Cloud",
        metadata_storage="separate_local",
        read_only_mode="AST guard + read-only role",
        sqlglot_dialect="snowflake",
        icon_key="snowflake",
        placeholder_host="xy12345.us-east-1",
        placeholder_db="ANALYTICS",
        secret_ref_default="env://SNOWFLAKE_KEY_PASSPHRASE",
        limitations='Requires optional extra: pip install "rad-sdb[snowflake]".',
        doc_section="snowflake",
        capabilities={
            "schemas": True,
            "views": True,
            "materialized_views": True,
            "comments": True,
        },
    ),
    ProviderSpec(
        id="databricks",
        display_name="Databricks",
        short_desc="SQL Warehouse & Unity Catalog",
        category=ProviderCategory.WAREHOUSE,
        engine_family="databricks",
        dialect="databricks",
        driver_module="databricks",
        driver_package="databricks-sql-connector",
        install_extra="databricks",
        default_port=None,
        auth_methods=("token", "oauth"),
        support_status=SupportStatus.PARTIALLY_SUPPORTED,
        supported_versions="Databricks SQL / Unity",
        metadata_storage="separate_local",
        read_only_mode="AST guard + Unity Catalog SELECT grant",
        sqlglot_dialect="databricks",
        icon_key="databricks",
        placeholder_host="adb-123456.azuredatabricks.net",
        placeholder_db="main",
        secret_ref_default="env://DATABRICKS_TOKEN",
        limitations='Requires optional extra: pip install "rad-sdb[databricks]".',
        doc_section="databricks",
        capabilities={
            "schemas": True,
            "views": True,
            "materialized_views": True,
            "comments": True,
        },
    ),
    ProviderSpec(
        id="custom",
        display_name="Custom DB",
        short_desc="Connection URL or manual dialect",
        category=ProviderCategory.CUSTOM,
        engine_family="custom",
        dialect="custom",
        driver_module="sqlalchemy",
        driver_package="varies by dialect",
        default_port=5432,
        default_username="readonly_user",
        default_ssl_mode="",
        ssl_modes=_SSL_MODES_CUSTOM,
        auth_methods=("password", "none"),
        support_status=SupportStatus.PARTIALLY_SUPPORTED,
        supported_versions="Any installed SQLAlchemy dialect",
        metadata_storage="separate_local",
        read_only_mode="AST guard + session read-only where supported",
        sqlglot_dialect="postgres",
        icon_key="custom",
        placeholder_host="127.0.0.1",
        placeholder_db="my_database",
        secret_ref_default="none://",
        limitations="Requires the matching Python SQLAlchemy driver installed in your environment.",
        doc_section="custom-db",
        capabilities={
            "schemas": True,
            "views": True,
            "foreign_keys": True,
            "indexes": True,
        },
    ),
)

PROVIDER_SPEC_MAP: dict[str, ProviderSpec] = {p.id: p for p in PROVIDER_SPECS}


def get_provider_spec(provider_id: str) -> ProviderSpec | None:
    return PROVIDER_SPEC_MAP.get((provider_id or "").strip().lower())


def is_allowed_provider(provider_id: str) -> bool:
    return (provider_id or "").strip().lower() in PROVIDER_SPEC_MAP


def resolve_engine_family(provider_id: str, extra_options: dict[str, Any] | None = None) -> str:
    """Resolve underlying connector engine family for an allowed provider (or internal sqlite)."""
    low = (provider_id or "").strip().lower()
    if low == "custom":
        chosen = str((extra_options or {}).get("dialect") or "").strip().lower()
        if chosen in ALLOWED_CUSTOM_DIALECTS:
            return ALLOWED_CUSTOM_DIALECTS[chosen][1]
        return "custom"
    spec = get_provider_spec(low)
    if spec is not None:
        return spec.engine_family
    if low == "sqlite":
        return "sqlite"
    return low


def resolve_sqlglot_dialect(provider_id: str, extra_options: dict[str, Any] | None = None) -> str:
    low = (provider_id or "").strip().lower()
    if low == "custom":
        fam = resolve_engine_family(low, extra_options)
        return ENGINE_SQLGLOT_DIALECT.get(fam, "postgres")
    spec = get_provider_spec(low)
    if spec is not None:
        return spec.sqlglot_dialect
    fam = resolve_engine_family(low, extra_options)
    return ENGINE_SQLGLOT_DIALECT.get(fam, "mysql")


def is_driver_installed(module_name: str) -> bool:
    clean = (module_name or "").strip().split(".")[0]
    if not clean:
        return False
    if clean == "sqlite3":
        return True
    try:
        return importlib.util.find_spec(clean) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def mask_connection_url(raw_url: str) -> str:
    """Mask any password inside a database URL/URI so secrets never leak to logs or UI."""
    if not raw_url:
        return ""
    return _PASSWORD_IN_URL_RE.sub(r"\1***\3", raw_url)


def validate_database_host(host: str | None) -> str:
    """Block cloud metadata IPs, link-local, multicast, unspecified, and .internal hosts.

    Permits localhost, 127.0.0.1, public domains, and normal LAN DB servers while
    blocking SSRF attacks against cloud instance metadata endpoints.
    """
    clean = (host or "").strip()
    if not clean:
        return clean
    low = clean.lower()
    if low.endswith(".internal") or low == "metadata.google.internal":
        raise ValueError(f"Database host '{clean}' is blocked as an internal metadata domain.")

    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    try:
        ips.append(ipaddress.ip_address(low))
    except ValueError:
        try:
            for info in socket.getaddrinfo(low, None, proto=socket.IPPROTO_TCP):
                ips.append(ipaddress.ip_address(str(info[4][0])))
        except Exception:
            pass

    for ip in ips:
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError(
                f"Database host '{clean}' resolves to a blocked link-local/metadata/unspecified IP ({ip})."
            )
    return clean


def parse_custom_db_url(raw_url: str) -> dict[str, Any]:
    """Safely parse and validate a Custom DB SQLAlchemy connection URL.

    Blocks unsafe schemes, control characters, and SSRF metadata hosts.
    Password is only returned in-memory for immediate encryption into SecretVault.
    """
    clean = (raw_url or "").strip()
    if not clean:
        raise ValueError("Connection URL is required.")
    if any(ch in clean for ch in ("\r", "\n", "\x00")):
        raise ValueError("Connection URL contains invalid control characters.")
    if "://" not in clean:
        raise ValueError("Connection URL must include a scheme (e.g. postgresql+psycopg://... or mysql+pymysql://...).")

    scheme_raw = clean.split("://", 1)[0].strip().lower()
    if scheme_raw not in ALLOWED_CUSTOM_DIALECTS:
        allowed = ", ".join(sorted({"postgresql+psycopg", "mysql+pymysql", "mariadb", "mssql+pyodbc", "oracle+oracledb", "sqlite", "duckdb", "clickhouse", "trino", "presto"}))
        raise ValueError(
            f"Unsupported database dialect '{scheme_raw}'. Supported examples: {allowed}."
        )

    drivername, engine_family, driver_module, default_port = ALLOWED_CUSTOM_DIALECTS[scheme_raw]

    if engine_family in ("sqlite", "duckdb"):
        rest = clean.split("://", 1)[1]
        raw_path = unquote(rest)
        if clean.startswith(f"{scheme_raw}:///") and raw_path.startswith("/"):
            # Strip ONLY the single SQLAlchemy URI separator slash so POSIX absolute
            # paths (sqlite:////tmp/db.sqlite -> /tmp/db.sqlite) stay absolute while
            # Windows paths (sqlite:///C:/db.sqlite -> C:/db.sqlite) lose the leading '/'.
            db_path = raw_path[1:]
        else:
            db_path = raw_path
        if not db_path:
            raise ValueError(f"{engine_family} URL must specify a database file path.")
        return {
            "dialect": drivername,
            "engine_family": engine_family,
            "driver_module": driver_module,
            "driver_installed": is_driver_installed(driver_module),
            "host": None,
            "port": None,
            "database_name": db_path,
            "username": None,
            "password": None,
            "query": {},
            "masked_url": f"{drivername}:///{db_path}",
        }

    parsed = urlparse(clean)
    host = validate_database_host(parsed.hostname)
    if not host:
        raise ValueError("Connection URL must include a valid hostname.")
    try:
        port = parsed.port or default_port
    except ValueError as exc:
        raise ValueError("Connection URL contains an invalid port number.") from exc
    db_name = unquote((parsed.path or "").lstrip("/"))
    if not db_name:
        raise ValueError("Connection URL must include a database name after the host.")
    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else None
    query_dict = dict(parse_qsl(parsed.query, keep_blank_values=False))

    safe_user = f"{quote_plus(username)}:***" if username else ""
    auth_part = f"{safe_user}@" if safe_user else ""
    port_part = f":{port}" if port else ""
    masked = f"{drivername}://{auth_part}{host}{port_part}/{db_name}"

    return {
        "dialect": drivername,
        "engine_family": engine_family,
        "driver_module": driver_module,
        "driver_installed": is_driver_installed(driver_module),
        "host": host,
        "port": port,
        "database_name": db_name,
        "username": username,
        "password": password,
        "query": query_dict,
        "masked_url": masked,
    }


def parse_mongo_uri(raw_uri: str) -> dict[str, Any]:
    """Safely parse and validate a ``mongodb://`` or ``mongodb+srv://`` URI.

    Blocks non-Mongo schemes, control characters, and SSRF metadata hosts.
    Password is only returned in-memory for immediate encryption into SecretVault.
    """
    clean = (raw_uri or "").strip()
    if not clean:
        raise ValueError("MongoDB URI is required.")
    if any(ch in clean for ch in ("\r", "\n", "\x00")):
        raise ValueError("MongoDB URI contains invalid control characters.")
    if not (clean.startswith("mongodb://") or clean.startswith("mongodb+srv://")):
        raise ValueError("MongoDB URI must start with 'mongodb://' or 'mongodb+srv://'.")

    parsed = urlparse(clean)
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc
    if not netloc:
        raise ValueError("MongoDB URI must include a valid host.")

    # Handle credentials (may contain percent-encoded chars)
    username: str | None = None
    password: str | None = None
    host_part = netloc
    if "@" in netloc:
        creds, host_part = netloc.rsplit("@", 1)
        if ":" in creds:
            raw_u, raw_p = creds.split(":", 1)
            username = unquote(raw_u) or None
            password = unquote(raw_p)
        else:
            username = unquote(creds) or None

    # Validate every host in comma-separated replica set strings
    hosts = [h.strip() for h in host_part.split(",") if h.strip()]
    if not hosts:
        raise ValueError("MongoDB URI must include at least one hostname.")
    first_host: str | None = None
    first_port: int | None = None
    for entry in hosts:
        if entry.startswith("[") and "]" in entry:
            h_only, rest = entry[1:].split("]", 1)
            p_val = int(rest[1:]) if rest.startswith(":") and rest[1:] else None
        elif ":" in entry:
            h_only, p_str = entry.rsplit(":", 1)
            try:
                p_val = int(p_str)
            except ValueError as exc:
                raise ValueError(f"Invalid port in MongoDB URI host '{entry}'.") from exc
        else:
            h_only, p_val = entry, None
        safe_h = validate_database_host(h_only)
        if first_host is None:
            first_host = safe_h
            first_port = p_val if p_val is not None else (None if scheme == "mongodb+srv" else 27017)

    db_name = unquote((parsed.path or "").lstrip("/").split("/", 1)[0])
    query_dict = dict(parse_qsl(parsed.query, keep_blank_values=False))
    auth_source = query_dict.get("authSource")

    safe_user = f"{quote_plus(username)}:***" if username else ""
    auth_prefix = f"{safe_user}@" if safe_user else ""
    masked = f"{scheme}://{auth_prefix}{host_part}/{db_name}"
    if parsed.query:
        masked = f"{masked}?{parsed.query}"

    return {
        "scheme": scheme,
        "host": first_host,
        "port": first_port,
        "database_name": db_name,
        "username": username,
        "password": password,
        "auth_source": auth_source,
        "query": query_dict,
        "masked_url": masked,
    }


def build_mongo_client_args(
    *,
    host: str | None,
    port: int | None,
    username: str | None,
    password: str | None,
    extra_options: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build a safe MongoDB ``(uri, client_kwargs)`` pair without leaking credentials.

    Lives in ``rad_sdb.core`` so both ``connectors.mongodb`` and ``agent.mongo_guard``
    share one implementation while preserving module dependency boundaries.
    """
    opts = extra_options or {}
    timeout_s = max(1, min(int(opts.get("connect_timeout") or 15), 60))
    timeout_ms = timeout_s * 1000
    kwargs: dict[str, Any] = {
        "serverSelectionTimeoutMS": timeout_ms,
        "connectTimeoutMS": timeout_ms,
        "socketTimeoutMS": timeout_ms,
        "appname": "rad-sdb",
    }

    ssl_mode = str(opts.get("ssl_mode") or "").strip().lower()
    ca_path = str(opts.get("ssl_ca_path") or "").strip()
    if ssl_mode in ("required", "require", "verify_ca", "verify-ca", "verify_identity", "verify-full"):
        kwargs["tls"] = True
        if ca_path:
            kwargs["tlsCAFile"] = ca_path
    elif ssl_mode in ("disabled", "disable"):
        kwargs["tls"] = False

    raw_uri = str(opts.get("mongo_uri") or "").strip()
    if raw_uri:
        parsed = parse_mongo_uri(raw_uri)
        if password is not None and parsed["username"] and not parsed["password"]:
            scheme = parsed["scheme"]
            u = quote_plus(parsed["username"])
            p = quote_plus(password)
            host_seg = f"{parsed['host']}:{parsed['port']}" if parsed["port"] else f"{parsed['host']}"
            auth_src = str(opts.get("auth_source") or parsed.get("auth_source") or "")
            q = f"?authSource={quote_plus(auth_src)}" if auth_src else ""
            raw_uri = f"{scheme}://{u}:{p}@{host_seg}/{parsed['database_name']}{q}"
        return raw_uri, kwargs

    safe_host = validate_database_host(host or "127.0.0.1")
    eff_port = port or 27017
    if username and password is not None:
        u = quote_plus(username)
        p = quote_plus(password)
        uri = f"mongodb://{u}:{p}@{safe_host}:{eff_port}/"
        auth_src = str(opts.get("auth_source") or "").strip()
        if auth_src:
            kwargs["authSource"] = auth_src
    elif username:
        u = quote_plus(username)
        uri = f"mongodb://{u}@{safe_host}:{eff_port}/"
    else:
        uri = f"mongodb://{safe_host}:{eff_port}/"
    return uri, kwargs


def build_ssl_connect_args(engine_family: str, extra_options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Translate normalized ``ssl_mode`` & ``ssl_ca_path`` into DBAPI connect_args."""
    opts = extra_options or {}
    ssl_mode = str(opts.get("ssl_mode") or "").strip().lower()
    ca_path = str(opts.get("ssl_ca_path") or "").strip()
    args: dict[str, Any] = {}
    if engine_family in ("mysql", "mariadb") and ssl_mode in (
        "required",
        "verify_ca",
        "verify_identity",
        "require",
        "verify-full",
    ):
        ssl_cfg: dict[str, Any] = {}
        if ca_path:
            ssl_cfg["ca"] = ca_path
        if ssl_mode in ("verify_identity", "verify-full"):
            ssl_cfg["check_hostname"] = True
        args["ssl"] = ssl_cfg or {"ssl_mode": "REQUIRED"}
    elif engine_family == "postgres":
        if ssl_mode:
            args["sslmode"] = ssl_mode
        if ca_path:
            args["sslrootcert"] = ca_path
    return args


def provider_catalog_payload() -> list[dict[str, Any]]:
    """Serialize the 6 allowed providers with live driver status for API & UI."""
    items: list[dict[str, Any]] = []
    for p in PROVIDER_SPECS:
        data = p.model_dump(mode="json")
        data["category_label"] = CATEGORY_LABELS[p.category]
        data["support_label"] = SUPPORT_LABELS[p.support_status]
        data["driver_installed"] = is_driver_installed(p.driver_module)
        data["install_cmd"] = (
            f'pip install "rad-sdb[{p.install_extra}]"' if p.install_extra else "Included"
        )
        items.append(data)
    return items
