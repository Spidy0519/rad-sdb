"""Repository interface Protocols implemented by ``udb.storage``.

Every read/write method requires ``workspace_id`` to prevent cross-tenant leakage.
"""

from __future__ import annotations

from typing import Protocol

from .models import (
    CatalogSnapshot,
    DataSource,
    JobStatus,
    ScanJob,
    ScanRun,
    ScanRunStatus,
    SchemaObject,
    SnapshotDiff,
    Workspace,
)


class WorkspaceRepository(Protocol):
    def create(self, workspace: Workspace) -> Workspace: ...
    def get(self, workspace_id: str) -> Workspace | None: ...
    def list_all(self) -> list[Workspace]: ...


class DataSourceRepository(Protocol):
    def create(self, source: DataSource) -> DataSource: ...
    def get(self, workspace_id: str, source_id: str) -> DataSource | None: ...
    def list_by_workspace(self, workspace_id: str) -> list[DataSource]: ...
    def update(self, source: DataSource) -> DataSource: ...
    def delete(self, workspace_id: str, source_id: str) -> bool: ...


class ScanRunRepository(Protocol):
    def create(self, run: ScanRun) -> ScanRun: ...
    def get(self, workspace_id: str, run_id: str) -> ScanRun | None: ...
    def list_by_source(self, workspace_id: str, source_id: str, limit: int = 50) -> list[ScanRun]: ...
    def update_status(
        self,
        workspace_id: str,
        run_id: str,
        status: ScanRunStatus,
        *,
        snapshot_id: str | None = None,
        error_message: str | None = None,
    ) -> ScanRun: ...


class SnapshotRepository(Protocol):
    def next_version(self, workspace_id: str, source_id: str) -> int: ...
    def save_staged(self, snapshot: CatalogSnapshot) -> CatalogSnapshot: ...
    def get(
        self,
        workspace_id: str,
        snapshot_id: str,
        *,
        include_objects: bool = True,
    ) -> CatalogSnapshot | None: ...
    def list_by_source(
        self, workspace_id: str, source_id: str, limit: int = 50
    ) -> list[CatalogSnapshot]: ...
    def list_objects(
        self,
        workspace_id: str,
        snapshot_id: str,
        *,
        schema_name: str | None = None,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[SchemaObject], int]: ...
    def get_object(
        self, workspace_id: str, snapshot_id: str, object_id: str
    ) -> SchemaObject | None: ...
    def activate_atomic(
        self, workspace_id: str, source_id: str, snapshot_id: str
    ) -> CatalogSnapshot: ...


class DiffRepository(Protocol):
    def save(self, diff: SnapshotDiff) -> SnapshotDiff: ...
    def get_between(
        self, workspace_id: str, base_snapshot_id: str, target_snapshot_id: str
    ) -> SnapshotDiff | None: ...


class ScanJobRepository(Protocol):
    def enqueue(self, job: ScanJob) -> ScanJob: ...
    def claim_next(self) -> ScanJob | None: ...
    def complete(
        self,
        job_id: str,
        status: JobStatus,
        *,
        scan_run_id: str | None = None,
        error_message: str | None = None,
    ) -> ScanJob: ...
    def list_by_source(self, workspace_id: str, source_id: str, limit: int = 50) -> list[ScanJob]: ...
