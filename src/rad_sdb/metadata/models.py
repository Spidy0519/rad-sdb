"""Immutable canonical Pydantic v2 models for the metadata catalog."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from rad_sdb.core.secrets import SecretRef


def utc_now() -> datetime:
    return datetime.now(UTC)


class ProviderType(StrEnum):
    # Allowed user-facing database providers (strict 7-provider allowlist)
    MYSQL = "mysql"
    MARIADB = "mariadb"
    MONGODB = "mongodb"
    MSSQL = "mssql"
    SNOWFLAKE = "snowflake"
    DATABRICKS = "databricks"
    CUSTOM = "custom"
    # Internal test-fixture adapter only (not exposed in PROVIDER_SPECS, API catalog, or UI)
    SQLITE = "sqlite"


class ObjectType(StrEnum):
    TABLE = "table"
    VIEW = "view"
    MATERIALIZED_VIEW = "materialized_view"


class ConstraintType(StrEnum):
    PRIMARY_KEY = "primary_key"
    FOREIGN_KEY = "foreign_key"
    UNIQUE = "unique"
    CHECK = "check"


class SnapshotStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    STAGED = "staged"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    FAILED = "failed"


class ScanRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class DiffChangeType(StrEnum):
    ADDED = "added"
    REMOVED = "removed"
    CHANGED = "changed"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class Workspace(BaseModel, frozen=True):
    id: str
    name: str
    created_at: datetime = Field(default_factory=utc_now)


class DataSource(BaseModel, frozen=True):
    id: str
    workspace_id: str
    name: str
    provider: ProviderType
    host: str | None = None
    port: int | None = None
    database_name: str
    username: str | None = None
    secret_ref: SecretRef = Field(default_factory=SecretRef)
    include_schemas: tuple[str, ...] = ()
    exclude_schemas: tuple[str, ...] = ()
    extra_options: dict[str, Any] = Field(default_factory=dict)
    read_only_verified: bool = False
    active_snapshot_id: str | None = None
    schedule_interval_minutes: int | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ColumnDef(BaseModel, frozen=True):
    id: str
    name: str
    ordinal_position: int
    data_type: str
    normalized_type: str
    nullable: bool = True
    default_expr: str | None = None
    is_primary_key: bool = False
    comment: str | None = None
    enum_values: tuple[str, ...] = ()
    content_hash: str = ""


class ConstraintDef(BaseModel, frozen=True):
    id: str
    name: str | None = None
    constraint_type: ConstraintType
    columns: tuple[str, ...] = ()
    referred_schema: str | None = None
    referred_table: str | None = None
    referred_columns: tuple[str, ...] = ()
    check_expr: str | None = None
    content_hash: str = ""


class IndexDef(BaseModel, frozen=True):
    id: str
    name: str
    columns: tuple[str, ...] = ()
    unique: bool = False
    where_expr: str | None = None
    content_hash: str = ""


class SchemaObject(BaseModel, frozen=True):
    id: str
    schema_name: str
    name: str
    object_type: ObjectType = ObjectType.TABLE
    comment: str | None = None
    columns: tuple[ColumnDef, ...] = ()
    constraints: tuple[ConstraintDef, ...] = ()
    indexes: tuple[IndexDef, ...] = ()
    content_hash: str = ""

    @property
    def qualified_name(self) -> str:
        return f"{self.schema_name}.{self.name}"


class CatalogSnapshot(BaseModel, frozen=True):
    id: str
    workspace_id: str
    source_id: str
    scan_run_id: str
    version_number: int
    status: SnapshotStatus = SnapshotStatus.STAGED
    provider_server_version: str | None = None
    content_hash: str = ""
    object_count: int = 0
    column_count: int = 0
    objects: tuple[SchemaObject, ...] = ()
    created_at: datetime = Field(default_factory=utc_now)
    activated_at: datetime | None = None


class ScanRun(BaseModel, frozen=True):
    id: str
    workspace_id: str
    source_id: str
    status: ScanRunStatus = ScanRunStatus.PENDING
    trigger: str = "manual"
    snapshot_id: str | None = None
    error_message: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now)


class FieldDelta(BaseModel, frozen=True):
    field: str
    old_value: Any = None
    new_value: Any = None


class ColumnChange(BaseModel, frozen=True):
    schema_name: str
    object_name: str
    column_name: str
    change_type: DiffChangeType
    deltas: tuple[FieldDelta, ...] = ()


class ObjectChange(BaseModel, frozen=True):
    schema_name: str
    object_name: str
    object_type: ObjectType
    change_type: DiffChangeType
    column_changes: tuple[ColumnChange, ...] = ()
    constraint_changes: tuple[FieldDelta, ...] = ()
    index_changes: tuple[FieldDelta, ...] = ()


class RenameCandidate(BaseModel, frozen=True):
    entity_type: str  # "table" | "column"
    schema_name: str
    object_name: str | None = None
    old_name: str
    new_name: str
    score: float
    certainty: str = "uncertain"
    reasons: tuple[str, ...] = ()


class SnapshotDiff(BaseModel, frozen=True):
    id: str
    workspace_id: str
    source_id: str
    base_snapshot_id: str
    target_snapshot_id: str
    object_changes: tuple[ObjectChange, ...] = ()
    rename_candidates: tuple[RenameCandidate, ...] = ()
    created_at: datetime = Field(default_factory=utc_now)

    @property
    def has_changes(self) -> bool:
        return bool(self.object_changes)


class ScanJob(BaseModel, frozen=True):
    id: str
    workspace_id: str
    source_id: str
    status: JobStatus = JobStatus.QUEUED
    trigger: str = "manual"
    scan_run_id: str | None = None
    error_message: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
