"""High-level scan execution, atomic snapshot activation, diff persistence, and rollback."""

from __future__ import annotations

from rad_sdb.connectors.registry import ConnectorRegistry
from rad_sdb.core.errors import NotFoundError
from rad_sdb.core.ids import new_id
from rad_sdb.core.logging import get_logger

from .diff import diff_snapshots
from .models import CatalogSnapshot, ScanRun, ScanRunStatus
from .repositories import (
    DataSourceRepository,
    DiffRepository,
    ScanRunRepository,
    SnapshotRepository,
)
from .scanner import scan_source

logger = get_logger("rad_sdb.metadata.activation")


def execute_scan_and_activate(
    *,
    workspace_id: str,
    source_id: str,
    trigger: str = "manual",
    source_repo: DataSourceRepository,
    run_repo: ScanRunRepository,
    snapshot_repo: SnapshotRepository,
    diff_repo: DiffRepository,
    registry: ConnectorRegistry,
    batch_size: int = 50,
    allow_empty_snapshot: bool = False,
) -> tuple[ScanRun, CatalogSnapshot | None]:
    """Run a scan, stage a new immutable snapshot, and atomically activate it.

    If ANY step fails, the run is marked FAILED and the previous active snapshot
    remains completely untouched (Fixed Decision #3).
    """
    source = source_repo.get(workspace_id, source_id)
    if source is None:
        raise NotFoundError("Data source not found.", details={"source_id": source_id})

    previous_snap = (
        snapshot_repo.get(workspace_id, source.active_snapshot_id, include_objects=True)
        if source.active_snapshot_id
        else None
    )

    run = run_repo.create(
        ScanRun(
            id=new_id("run"),
            workspace_id=workspace_id,
            source_id=source_id,
            status=ScanRunStatus.RUNNING,
            trigger=trigger,
        )
    )
    run = run_repo.update_status(workspace_id, run.id, ScanRunStatus.RUNNING)

    try:
        version_number = snapshot_repo.next_version(workspace_id, source_id)
        staged, ro_verified = scan_source(
            source,
            registry=registry,
            scan_run_id=run.id,
            version_number=version_number,
            batch_size=batch_size,
            previous_object_count=previous_snap.object_count if previous_snap else 0,
            allow_empty_snapshot=allow_empty_snapshot,
        )
        saved = snapshot_repo.save_staged(staged)
        activated = snapshot_repo.activate_atomic(workspace_id, source_id, saved.id)

        updated_source = source_repo.get(workspace_id, source_id)
        if updated_source is not None and updated_source.read_only_verified != ro_verified:
            source_repo.update(updated_source.model_copy(update={"read_only_verified": ro_verified}))

        if previous_snap is not None:
            diff_obj = diff_snapshots(previous_snap, saved)
            diff_repo.save(diff_obj)

        finished_run = run_repo.update_status(
            workspace_id, run.id, ScanRunStatus.SUCCEEDED, snapshot_id=activated.id
        )
        logger.info(
            "scan_activated",
            workspace_id=workspace_id,
            source_id=source_id,
            run_id=run.id,
            snapshot_id=activated.id,
            version=activated.version_number,
        )
        return finished_run, activated
    except Exception as exc:
        logger.warning(
            "scan_failed_active_preserved",
            workspace_id=workspace_id,
            source_id=source_id,
            run_id=run.id,
            error=str(exc),
        )
        failed_run = run_repo.update_status(
            workspace_id, run.id, ScanRunStatus.FAILED, error_message=str(exc)
        )
        return failed_run, None


def rollback_snapshot(
    *,
    workspace_id: str,
    source_id: str,
    target_snapshot_id: str,
    snapshot_repo: SnapshotRepository,
) -> CatalogSnapshot:
    """Atomically switch active snapshot pointer to an existing immutable snapshot."""
    return snapshot_repo.activate_atomic(workspace_id, source_id, target_snapshot_id)
