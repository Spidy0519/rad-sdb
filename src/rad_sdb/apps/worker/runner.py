"""DB-backed scan job worker and interval schedule helper."""

from __future__ import annotations

from datetime import UTC, datetime

from rad_sdb.connectors.registry import ConnectorRegistry
from rad_sdb.core.ids import new_id
from rad_sdb.metadata.activation import execute_scan_and_activate
from rad_sdb.metadata.models import JobStatus, ScanJob, ScanRunStatus
from rad_sdb.metadata.repositories import (
    DataSourceRepository,
    DiffRepository,
    ScanJobRepository,
    ScanRunRepository,
    SnapshotRepository,
)


class ScanWorker:
    """Claims queued scan jobs and executes them without blocking callers."""

    def __init__(
        self,
        *,
        job_repo: ScanJobRepository,
        source_repo: DataSourceRepository,
        run_repo: ScanRunRepository,
        snapshot_repo: SnapshotRepository,
        diff_repo: DiffRepository,
        registry: ConnectorRegistry,
        batch_size: int = 50,
    ) -> None:
        self._job_repo = job_repo
        self._source_repo = source_repo
        self._run_repo = run_repo
        self._snapshot_repo = snapshot_repo
        self._diff_repo = diff_repo
        self._registry = registry
        self._batch_size = batch_size

    def enqueue_scan(self, workspace_id: str, source_id: str, *, trigger: str = "manual") -> ScanJob:
        return self._job_repo.enqueue(
            ScanJob(
                id=new_id("job"),
                workspace_id=workspace_id,
                source_id=source_id,
                trigger=trigger,
            )
        )

    def enqueue_due_scheduled(self, workspace_id: str, *, now: datetime | None = None) -> list[ScanJob]:
        current = now or datetime.now(UTC)
        enqueued: list[ScanJob] = []
        for src in self._source_repo.list_by_workspace(workspace_id):
            interval = src.schedule_interval_minutes
            if not interval or interval <= 0:
                continue
            runs = self._run_repo.list_by_source(workspace_id, src.id, limit=1)
            if not runs:
                enqueued.append(self.enqueue_scan(workspace_id, src.id, trigger="scheduled"))
                continue
            last_ts = runs[0].finished_at or runs[0].created_at
            elapsed_min = (current - last_ts).total_seconds() / 60.0
            if elapsed_min >= interval:
                enqueued.append(self.enqueue_scan(workspace_id, src.id, trigger="scheduled"))
        return enqueued

    def run_once(self) -> ScanJob | None:
        job = self._job_repo.claim_next()
        if job is None:
            return None
        try:
            run, _snap = execute_scan_and_activate(
                workspace_id=job.workspace_id,
                source_id=job.source_id,
                trigger=job.trigger,
                source_repo=self._source_repo,
                run_repo=self._run_repo,
                snapshot_repo=self._snapshot_repo,
                diff_repo=self._diff_repo,
                registry=self._registry,
                batch_size=self._batch_size,
            )
            status = (
                JobStatus.COMPLETED if run.status == ScanRunStatus.SUCCEEDED else JobStatus.FAILED
            )
            return self._job_repo.complete(
                job.id, status, scan_run_id=run.id, error_message=run.error_message
            )
        except Exception as exc:
            return self._job_repo.complete(job.id, JobStatus.FAILED, error_message=str(exc))
