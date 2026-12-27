"""Connector registry mapping provider names to factory builders."""

from __future__ import annotations

from collections.abc import Callable

from rad_sdb.core.config import get_settings
from rad_sdb.core.errors import ConnectorError
from rad_sdb.core.secrets import DefaultSecretResolver, SecretResolver

from .base import SourceConnectionSpec, SourceConnector
from .databricks import DatabricksConnector
from .mssql import MSSQLConnector
from .mysql import MySQLConnector
from .postgres import PostgresConnector
from .snowflake import SnowflakeConnector
from .sqlite import SQLiteConnector

ConnectorFactory = Callable[[SourceConnectionSpec, SecretResolver], SourceConnector]


class ConnectorRegistry:
    """Extensible registry of read-only database introspection connectors."""

    def __init__(self, secret_resolver: SecretResolver | None = None) -> None:
        self._resolver = secret_resolver or DefaultSecretResolver(
            allowed_file_dir=get_settings().secret_files_dir
        )
        self._factories: dict[str, ConnectorFactory] = {
            "sqlite": lambda spec, _res: SQLiteConnector(spec),
            "mysql": lambda spec, res: MySQLConnector(spec, res),
            "postgres": lambda spec, res: PostgresConnector(spec, res),
            "mssql": lambda spec, res: MSSQLConnector(spec, res),
            "snowflake": lambda spec, res: SnowflakeConnector(spec, res),
            "databricks": lambda spec, res: DatabricksConnector(spec, res),
        }

    def register(self, provider: str, factory: ConnectorFactory) -> None:
        self._factories[provider.lower()] = factory

    def supported_providers(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories.keys()))

    def create(self, spec: SourceConnectionSpec) -> SourceConnector:
        key = spec.provider.lower()
        factory = self._factories.get(key)
        if factory is None:
            supported = ", ".join(self.supported_providers())
            raise ConnectorError(f"Unsupported provider '{spec.provider}'. Supported: {supported}")
        return factory(spec, self._resolver)
