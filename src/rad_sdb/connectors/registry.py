"""Connector registry enforcing the strict 7-provider allowlist.

User-facing providers:
  ``mysql``, ``mariadb``, ``mongodb``, ``mssql``, ``snowflake``, ``databricks``, ``custom``.

``sqlite`` is kept solely as an internal test-fixture adapter and is NOT included in
``PROVIDER_SPECS``, ``GET /api/v1/providers``, ``GET /api/v1/providers/catalog``, or the UI.
"""

from __future__ import annotations

from collections.abc import Callable

from rad_sdb.core.config import get_settings
from rad_sdb.core.db_providers import ALLOWED_PROVIDER_IDS
from rad_sdb.core.errors import ConnectorError
from rad_sdb.core.secrets import DefaultSecretResolver, SecretResolver

from .base import SourceConnectionSpec, SourceConnector
from .custom import CustomDBConnector
from .databricks import DatabricksConnector
from .mongodb import MongoDBConnector
from .mssql import MSSQLConnector
from .mysql import MySQLConnector
from .snowflake import SnowflakeConnector
from .sqlite import SQLiteConnector

ConnectorFactory = Callable[[SourceConnectionSpec, SecretResolver], SourceConnector]


def _make_mysql(spec: SourceConnectionSpec, res: SecretResolver) -> SourceConnector:
    return MySQLConnector(spec, res)


def _make_mongodb(spec: SourceConnectionSpec, res: SecretResolver) -> SourceConnector:
    return MongoDBConnector(spec, res)


def _make_mssql(spec: SourceConnectionSpec, res: SecretResolver) -> SourceConnector:
    return MSSQLConnector(spec, res)


def _make_snowflake(spec: SourceConnectionSpec, res: SecretResolver) -> SourceConnector:
    return SnowflakeConnector(spec, res)


def _make_databricks(spec: SourceConnectionSpec, res: SecretResolver) -> SourceConnector:
    return DatabricksConnector(spec, res)


def _make_custom(spec: SourceConnectionSpec, res: SecretResolver) -> SourceConnector:
    return CustomDBConnector(spec, res)


def _make_sqlite_internal(spec: SourceConnectionSpec, _res: SecretResolver) -> SourceConnector:
    return SQLiteConnector(spec)


_DEFAULT_FACTORIES: dict[str, ConnectorFactory] = {
    "mysql": _make_mysql,
    "mariadb": _make_mysql,
    "mongodb": _make_mongodb,
    "mssql": _make_mssql,
    "snowflake": _make_snowflake,
    "databricks": _make_databricks,
    "custom": _make_custom,
    # Internal test-fixture adapter (not listed by supported_providers() / UI catalog)
    "sqlite": _make_sqlite_internal,
}


class ConnectorRegistry:
    """Extensible registry of read-only database introspection connectors."""

    def __init__(self, secret_resolver: SecretResolver | None = None) -> None:
        self._resolver = secret_resolver or DefaultSecretResolver(
            allowed_file_dir=get_settings().secret_files_dir
        )
        self._factories: dict[str, ConnectorFactory] = dict(_DEFAULT_FACTORIES)

    def register(self, provider: str, factory: ConnectorFactory) -> None:
        self._factories[provider.lower()] = factory

    def supported_providers(self) -> tuple[str, ...]:
        """Return only the 7 allowed user-facing database providers."""
        return ALLOWED_PROVIDER_IDS

    def create(self, spec: SourceConnectionSpec) -> SourceConnector:
        key = spec.provider.lower()
        factory = self._factories.get(key)
        if factory is None:
            supported = ", ".join(self.supported_providers())
            raise ConnectorError(f"Unsupported provider '{spec.provider}'. Supported: {supported}")
        return factory(spec, self._resolver)
