"""Connector protocol, raw DTOs, and capability metadata (depends only on core)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from rad_sdb.core.secrets import SecretRef


@dataclass(frozen=True)
class SourceConnectionSpec:
    """Resolved connection parameters handed to a connector at runtime."""

    provider: str
    database_name: str
    host: str | None = None
    port: int | None = None
    username: str | None = None
    secret_ref: SecretRef = field(default_factory=SecretRef)
    include_schemas: tuple[str, ...] = ()
    exclude_schemas: tuple[str, ...] = ()
    extra_options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConnectorCapabilities:
    provider: str
    schemas: bool = True
    views: bool = True
    materialized_views: bool = False
    check_constraints: bool = False
    comments: bool = False
    partial_indexes: bool = False
    enum_values: bool = False
    foreign_keys: bool = True
    unique_constraints: bool = True
    indexes: bool = True
    read_only_session_enforced: bool = True
    server_version: str | None = None


@dataclass(frozen=True)
class RawColumn:
    name: str
    ordinal_position: int
    data_type: str
    nullable: bool = True
    default_expr: str | None = None
    is_primary_key: bool = False
    comment: str | None = None
    enum_values: tuple[str, ...] = ()


@dataclass(frozen=True)
class RawConstraint:
    name: str | None
    constraint_type: str  # primary_key | foreign_key | unique | check
    columns: tuple[str, ...] = ()
    referred_schema: str | None = None
    referred_table: str | None = None
    referred_columns: tuple[str, ...] = ()
    check_expr: str | None = None


@dataclass(frozen=True)
class RawIndex:
    name: str
    columns: tuple[str, ...] = ()
    unique: bool = False
    where_expr: str | None = None


@dataclass(frozen=True)
class RawSchemaObject:
    schema_name: str
    name: str
    object_type: str  # table | view | materialized_view
    comment: str | None = None
    columns: tuple[RawColumn, ...] = ()
    constraints: tuple[RawConstraint, ...] = ()
    indexes: tuple[RawIndex, ...] = ()


@dataclass(frozen=True)
class ConnectionTestResult:
    ok: bool
    provider: str
    server_version: str | None = None
    read_only_verified: bool = False
    message: str = ""


@dataclass(frozen=True)
class LiveSchemaFingerprint:
    """Cheap single-query fingerprint of business tables/columns (excludes _udb_*)."""

    fingerprint_hash: str
    object_count: int
    column_count: int


class SourceConnector(Protocol):
    """Read-only database schema introspection connector."""

    provider: str

    def capabilities(self) -> ConnectorCapabilities: ...
    def test_connection(self) -> ConnectionTestResult: ...
    def compute_live_fingerprint(self) -> LiveSchemaFingerprint: ...
    def list_schemas(self) -> list[str]: ...
    def discover_objects(self, schema_name: str) -> list[tuple[str, str]]: ...
    def introspect_object(
        self, schema_name: str, object_name: str, object_type: str
    ) -> RawSchemaObject: ...
    def close(self) -> None: ...
