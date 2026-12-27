"""SQLAlchemy repository implementations with strict workspace scoping."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import asc, desc, func, or_, select, update
from sqlalchemy.orm import Session

from rad_sdb.core.errors import ConflictError, NotFoundError
from rad_sdb.core.secrets import SecretRef
from rad_sdb.metadata.models import (
    CatalogSnapshot,
    ColumnDef,
    ConstraintDef,
    ConstraintType,
    DataSource,
    IndexDef,
    JobStatus,
    ObjectType,
    ProviderType,
    ScanJob,
    ScanRun,
    ScanRunStatus,
    SchemaObject,
    SnapshotDiff,
    SnapshotStatus,
    Workspace,
)
from rad_sdb.reference_model.models import (
    ConceptDef,
    MappingCandidate,
    MappingEvidence,
    MappingStatus,
    ReferenceModelVersion,
    ReviewAction,
    ReviewDecision,
)

from .database import MetadataDatabase
from .models import (
    ColumnDefRow,
    ConstraintDefRow,
    DataSourceRow,
    IndexDefRow,
    MappingCandidateRow,
    MappingEvidenceRow,
    ReferenceModelVersionRow,
    ReviewDecisionRow,
    ScanJobRow,
    ScanRunRow,
    SchemaObjectRow,
    SnapshotDiffRow,
    SnapshotRow,
    WorkspaceRow,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _to_workspace(row: WorkspaceRow) -> Workspace:
    return Workspace(id=row.id, name=row.name, created_at=_as_utc(row.created_at) or _utcnow())


def _to_source(row: DataSourceRow) -> DataSource:
    return DataSource(
        id=row.id,
        workspace_id=row.workspace_id,
        name=row.name,
        provider=ProviderType(row.provider),
        host=row.host,
        port=row.port,
        database_name=row.database_name,
        username=row.username,
        secret_ref=SecretRef(uri=row.secret_ref_uri),
        include_schemas=tuple(row.include_schemas or ()),
        exclude_schemas=tuple(row.exclude_schemas or ()),
        extra_options=dict(row.extra_options or {}),
        read_only_verified=row.read_only_verified,
        active_snapshot_id=row.active_snapshot_id,
        schedule_interval_minutes=row.schedule_interval_minutes,
        created_at=_as_utc(row.created_at) or _utcnow(),
        updated_at=_as_utc(row.updated_at) or _utcnow(),
    )


def _to_scan_run(row: ScanRunRow) -> ScanRun:
    return ScanRun(
        id=row.id,
        workspace_id=row.workspace_id,
        source_id=row.source_id,
        status=ScanRunStatus(row.status),
        trigger=row.trigger,
        snapshot_id=row.snapshot_id,
        error_message=row.error_message,
        started_at=_as_utc(row.started_at),
        finished_at=_as_utc(row.finished_at),
        created_at=_as_utc(row.created_at) or _utcnow(),
    )


def _to_job(row: ScanJobRow) -> ScanJob:
    return ScanJob(
        id=row.id,
        workspace_id=row.workspace_id,
        source_id=row.source_id,
        status=JobStatus(row.status),
        trigger=row.trigger,
        scan_run_id=row.scan_run_id,
        error_message=row.error_message,
        created_at=_as_utc(row.created_at) or _utcnow(),
        started_at=_as_utc(row.started_at),
        finished_at=_as_utc(row.finished_at),
    )


def _load_objects_for_rows(sess: Session, obj_rows: list[SchemaObjectRow]) -> list[SchemaObject]:
    if not obj_rows:
        return []
    obj_ids = [r.id for r in obj_rows]
    cols_by_obj: dict[str, list[ColumnDef]] = {oid: [] for oid in obj_ids}
    cons_by_obj: dict[str, list[ConstraintDef]] = {oid: [] for oid in obj_ids}
    idxs_by_obj: dict[str, list[IndexDef]] = {oid: [] for oid in obj_ids}

    for c in sess.scalars(
        select(ColumnDefRow)
        .where(ColumnDefRow.object_id.in_(obj_ids))
        .order_by(asc(ColumnDefRow.ordinal_position))
    ):
        cols_by_obj[c.object_id].append(
            ColumnDef(
                id=c.id,
                name=c.name,
                ordinal_position=c.ordinal_position,
                data_type=c.data_type,
                normalized_type=c.normalized_type,
                nullable=c.nullable,
                default_expr=c.default_expr,
                is_primary_key=c.is_primary_key,
                comment=c.comment,
                enum_values=tuple(c.enum_values or ()),
                content_hash=c.content_hash,
            )
        )

    for con in sess.scalars(
        select(ConstraintDefRow).where(ConstraintDefRow.object_id.in_(obj_ids))
    ):
        cons_by_obj[con.object_id].append(
            ConstraintDef(
                id=con.id,
                name=con.name,
                constraint_type=ConstraintType(con.constraint_type),
                columns=tuple(con.columns or ()),
                referred_schema=con.referred_schema,
                referred_table=con.referred_table,
                referred_columns=tuple(con.referred_columns or ()),
                check_expr=con.check_expr,
                content_hash=con.content_hash,
            )
        )

    for idx in sess.scalars(select(IndexDefRow).where(IndexDefRow.object_id.in_(obj_ids))):
        idxs_by_obj[idx.object_id].append(
            IndexDef(
                id=idx.id,
                name=idx.name,
                columns=tuple(idx.columns or ()),
                unique=idx.unique,
                where_expr=idx.where_expr,
                content_hash=idx.content_hash,
            )
        )

    return [
        SchemaObject(
            id=r.id,
            schema_name=r.schema_name,
            name=r.name,
            object_type=ObjectType(r.object_type),
            comment=r.comment,
            columns=tuple(cols_by_obj[r.id]),
            constraints=tuple(cons_by_obj[r.id]),
            indexes=tuple(idxs_by_obj[r.id]),
            content_hash=r.content_hash,
        )
        for r in obj_rows
    ]


class SQLWorkspaceRepository:
    def __init__(self, db: MetadataDatabase) -> None:
        self._db = db

    def create(self, workspace: Workspace) -> Workspace:
        with self._db.session() as sess:
            existing = sess.get(WorkspaceRow, workspace.id)
            if existing is not None:
                return _to_workspace(existing)
            row = WorkspaceRow(
                id=workspace.id, name=workspace.name, created_at=workspace.created_at
            )
            sess.add(row)
            sess.flush()
            return _to_workspace(row)

    def get(self, workspace_id: str) -> Workspace | None:
        with self._db.session() as sess:
            row = sess.get(WorkspaceRow, workspace_id)
            return _to_workspace(row) if row else None

    def list_all(self) -> list[Workspace]:
        with self._db.session() as sess:
            rows = sess.scalars(select(WorkspaceRow).order_by(asc(WorkspaceRow.created_at))).all()
            return [_to_workspace(r) for r in rows]


class SQLDataSourceRepository:
    def __init__(self, db: MetadataDatabase) -> None:
        self._db = db

    def create(self, source: DataSource) -> DataSource:
        with self._db.session() as sess:
            dup = sess.scalar(
                select(DataSourceRow).where(
                    DataSourceRow.workspace_id == source.workspace_id,
                    DataSourceRow.name == source.name,
                )
            )
            if dup is not None:
                raise ConflictError(
                    f"Data source '{source.name}' already exists in workspace.",
                    details={"workspace_id": source.workspace_id, "name": source.name},
                )
            row = DataSourceRow(
                id=source.id,
                workspace_id=source.workspace_id,
                name=source.name,
                provider=source.provider.value,
                host=source.host,
                port=source.port,
                database_name=source.database_name,
                username=source.username,
                secret_ref_uri=source.secret_ref.uri,
                include_schemas=list(source.include_schemas),
                exclude_schemas=list(source.exclude_schemas),
                extra_options=dict(source.extra_options),
                read_only_verified=source.read_only_verified,
                active_snapshot_id=source.active_snapshot_id,
                schedule_interval_minutes=source.schedule_interval_minutes,
                created_at=source.created_at,
                updated_at=source.updated_at,
            )
            sess.add(row)
            sess.flush()
            return _to_source(row)

    def get(self, workspace_id: str, source_id: str) -> DataSource | None:
        with self._db.session() as sess:
            row = sess.scalar(
                select(DataSourceRow).where(
                    DataSourceRow.workspace_id == workspace_id,
                    DataSourceRow.id == source_id,
                )
            )
            return _to_source(row) if row else None

    def list_by_workspace(self, workspace_id: str) -> list[DataSource]:
        with self._db.session() as sess:
            rows = sess.scalars(
                select(DataSourceRow)
                .where(DataSourceRow.workspace_id == workspace_id)
                .order_by(asc(DataSourceRow.name))
            ).all()
            return [_to_source(r) for r in rows]

    def update(self, source: DataSource) -> DataSource:
        with self._db.session() as sess:
            row = sess.scalar(
                select(DataSourceRow).where(
                    DataSourceRow.workspace_id == source.workspace_id,
                    DataSourceRow.id == source.id,
                )
            )
            if row is None:
                raise NotFoundError("Data source not found.", details={"source_id": source.id})
            row.name = source.name
            row.host = source.host
            row.port = source.port
            row.database_name = source.database_name
            row.username = source.username
            row.secret_ref_uri = source.secret_ref.uri
            row.include_schemas = list(source.include_schemas)
            row.exclude_schemas = list(source.exclude_schemas)
            row.extra_options = dict(source.extra_options)
            row.read_only_verified = source.read_only_verified
            row.active_snapshot_id = source.active_snapshot_id
            row.schedule_interval_minutes = source.schedule_interval_minutes
            row.updated_at = _utcnow()
            sess.flush()
            return _to_source(row)

    def delete(self, workspace_id: str, source_id: str) -> bool:
        with self._db.session() as sess:
            row = sess.scalar(
                select(DataSourceRow).where(
                    DataSourceRow.workspace_id == workspace_id,
                    DataSourceRow.id == source_id,
                )
            )
            if row is None:
                return False
            sess.delete(row)
            return True


class SQLScanRunRepository:
    def __init__(self, db: MetadataDatabase) -> None:
        self._db = db

    def create(self, run: ScanRun) -> ScanRun:
        with self._db.session() as sess:
            row = ScanRunRow(
                id=run.id,
                workspace_id=run.workspace_id,
                source_id=run.source_id,
                status=run.status.value,
                trigger=run.trigger,
                snapshot_id=run.snapshot_id,
                error_message=run.error_message,
                started_at=run.started_at,
                finished_at=run.finished_at,
                created_at=run.created_at,
            )
            sess.add(row)
            sess.flush()
            return _to_scan_run(row)

    def get(self, workspace_id: str, run_id: str) -> ScanRun | None:
        with self._db.session() as sess:
            row = sess.scalar(
                select(ScanRunRow).where(
                    ScanRunRow.workspace_id == workspace_id,
                    ScanRunRow.id == run_id,
                )
            )
            return _to_scan_run(row) if row else None

    def list_by_source(self, workspace_id: str, source_id: str, limit: int = 50) -> list[ScanRun]:
        with self._db.session() as sess:
            rows = sess.scalars(
                select(ScanRunRow)
                .where(
                    ScanRunRow.workspace_id == workspace_id,
                    ScanRunRow.source_id == source_id,
                )
                .order_by(desc(ScanRunRow.created_at))
                .limit(limit)
            ).all()
            return [_to_scan_run(r) for r in rows]

    def update_status(
        self,
        workspace_id: str,
        run_id: str,
        status: ScanRunStatus,
        *,
        snapshot_id: str | None = None,
        error_message: str | None = None,
    ) -> ScanRun:
        with self._db.session() as sess:
            row = sess.scalar(
                select(ScanRunRow).where(
                    ScanRunRow.workspace_id == workspace_id,
                    ScanRunRow.id == run_id,
                )
            )
            if row is None:
                raise NotFoundError("Scan run not found.", details={"run_id": run_id})
            row.status = status.value
            if snapshot_id is not None:
                row.snapshot_id = snapshot_id
            if error_message is not None:
                row.error_message = error_message
            now = _utcnow()
            if status == ScanRunStatus.RUNNING and row.started_at is None:
                row.started_at = now
            if status in {ScanRunStatus.SUCCEEDED, ScanRunStatus.FAILED}:
                row.finished_at = now
            sess.flush()
            return _to_scan_run(row)


class SQLSnapshotRepository:
    def __init__(self, db: MetadataDatabase) -> None:
        self._db = db

    def next_version(self, workspace_id: str, source_id: str) -> int:
        with self._db.session() as sess:
            current = sess.scalar(
                select(func.max(SnapshotRow.version_number)).where(
                    SnapshotRow.workspace_id == workspace_id,
                    SnapshotRow.source_id == source_id,
                )
            )
            return int(current or 0) + 1

    def save_staged(self, snapshot: CatalogSnapshot) -> CatalogSnapshot:
        with self._db.session() as sess:
            snap_row = SnapshotRow(
                id=snapshot.id,
                workspace_id=snapshot.workspace_id,
                source_id=snapshot.source_id,
                scan_run_id=snapshot.scan_run_id,
                version_number=snapshot.version_number,
                status=snapshot.status.value,
                provider_server_version=snapshot.provider_server_version,
                content_hash=snapshot.content_hash,
                object_count=len(snapshot.objects),
                column_count=sum(len(o.columns) for o in snapshot.objects),
                created_at=snapshot.created_at,
                activated_at=snapshot.activated_at,
            )
            sess.add(snap_row)
            sess.flush()
            for obj in snapshot.objects:
                sess.add(
                    SchemaObjectRow(
                        id=obj.id,
                        snapshot_id=snapshot.id,
                        workspace_id=snapshot.workspace_id,
                        schema_name=obj.schema_name,
                        name=obj.name,
                        object_type=obj.object_type.value,
                        comment=obj.comment,
                        content_hash=obj.content_hash,
                    )
                )
            sess.flush()
            for obj in snapshot.objects:
                for col in obj.columns:
                    sess.add(
                        ColumnDefRow(
                            id=col.id,
                            object_id=obj.id,
                            snapshot_id=snapshot.id,
                            workspace_id=snapshot.workspace_id,
                            name=col.name,
                            ordinal_position=col.ordinal_position,
                            data_type=col.data_type,
                            normalized_type=col.normalized_type,
                            nullable=col.nullable,
                            default_expr=col.default_expr,
                            is_primary_key=col.is_primary_key,
                            comment=col.comment,
                            enum_values=list(col.enum_values),
                            content_hash=col.content_hash,
                        )
                    )
                for con in obj.constraints:
                    sess.add(
                        ConstraintDefRow(
                            id=con.id,
                            object_id=obj.id,
                            snapshot_id=snapshot.id,
                            name=con.name,
                            constraint_type=con.constraint_type.value,
                            columns=list(con.columns),
                            referred_schema=con.referred_schema,
                            referred_table=con.referred_table,
                            referred_columns=list(con.referred_columns),
                            check_expr=con.check_expr,
                            content_hash=con.content_hash,
                        )
                    )
                for idx in obj.indexes:
                    sess.add(
                        IndexDefRow(
                            id=idx.id,
                            object_id=obj.id,
                            snapshot_id=snapshot.id,
                            name=idx.name,
                            columns=list(idx.columns),
                            unique=idx.unique,
                            where_expr=idx.where_expr,
                            content_hash=idx.content_hash,
                        )
                    )
            sess.flush()
            return snapshot.model_copy(
                update={
                    "object_count": len(snapshot.objects),
                    "column_count": sum(len(o.columns) for o in snapshot.objects),
                }
            )

    def get(
        self,
        workspace_id: str,
        snapshot_id: str,
        *,
        include_objects: bool = True,
    ) -> CatalogSnapshot | None:
        with self._db.session() as sess:
            row = sess.scalar(
                select(SnapshotRow).where(
                    SnapshotRow.workspace_id == workspace_id,
                    SnapshotRow.id == snapshot_id,
                )
            )
            if row is None:
                return None
            objects: list[SchemaObject] = []
            if include_objects:
                obj_rows = sess.scalars(
                    select(SchemaObjectRow)
                    .where(
                        SchemaObjectRow.workspace_id == workspace_id,
                        SchemaObjectRow.snapshot_id == snapshot_id,
                    )
                    .order_by(asc(SchemaObjectRow.schema_name), asc(SchemaObjectRow.name))
                ).all()
                objects = _load_objects_for_rows(sess, list(obj_rows))
            return CatalogSnapshot(
                id=row.id,
                workspace_id=row.workspace_id,
                source_id=row.source_id,
                scan_run_id=row.scan_run_id,
                version_number=row.version_number,
                status=SnapshotStatus(row.status),
                provider_server_version=row.provider_server_version,
                content_hash=row.content_hash,
                object_count=row.object_count,
                column_count=row.column_count,
                objects=tuple(objects),
                created_at=_as_utc(row.created_at) or _utcnow(),
                activated_at=_as_utc(row.activated_at),
            )

    def list_by_source(
        self, workspace_id: str, source_id: str, limit: int = 50
    ) -> list[CatalogSnapshot]:
        with self._db.session() as sess:
            rows = sess.scalars(
                select(SnapshotRow)
                .where(
                    SnapshotRow.workspace_id == workspace_id,
                    SnapshotRow.source_id == source_id,
                )
                .order_by(desc(SnapshotRow.version_number))
                .limit(limit)
            ).all()
            return [
                CatalogSnapshot(
                    id=r.id,
                    workspace_id=r.workspace_id,
                    source_id=r.source_id,
                    scan_run_id=r.scan_run_id,
                    version_number=r.version_number,
                    status=SnapshotStatus(r.status),
                    provider_server_version=r.provider_server_version,
                    content_hash=r.content_hash,
                    object_count=r.object_count,
                    column_count=r.column_count,
                    created_at=_as_utc(r.created_at) or _utcnow(),
                    activated_at=_as_utc(r.activated_at),
                )
                for r in rows
            ]

    def list_objects(
        self,
        workspace_id: str,
        snapshot_id: str,
        *,
        schema_name: str | None = None,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[SchemaObject], int]:
        with self._db.session() as sess:
            stmt = select(SchemaObjectRow).where(
                SchemaObjectRow.workspace_id == workspace_id,
                SchemaObjectRow.snapshot_id == snapshot_id,
            )
            if schema_name:
                stmt = stmt.where(SchemaObjectRow.schema_name == schema_name)
            if search:
                like = f"%{search}%"
                stmt = stmt.where(
                    or_(
                        SchemaObjectRow.name.ilike(like),
                        SchemaObjectRow.schema_name.ilike(like),
                        SchemaObjectRow.comment.ilike(like),
                    )
                )
            total = int(sess.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
            rows = sess.scalars(
                stmt.order_by(asc(SchemaObjectRow.schema_name), asc(SchemaObjectRow.name))
                .offset(offset)
                .limit(limit)
            ).all()
            return _load_objects_for_rows(sess, list(rows)), total

    def get_object(
        self, workspace_id: str, snapshot_id: str, object_id: str
    ) -> SchemaObject | None:
        with self._db.session() as sess:
            row = sess.scalar(
                select(SchemaObjectRow).where(
                    SchemaObjectRow.workspace_id == workspace_id,
                    SchemaObjectRow.snapshot_id == snapshot_id,
                    SchemaObjectRow.id == object_id,
                )
            )
            if row is None:
                return None
            return _load_objects_for_rows(sess, [row])[0]

    def activate_atomic(
        self, workspace_id: str, source_id: str, snapshot_id: str
    ) -> CatalogSnapshot:
        """Atomically promote a snapshot to ACTIVE and supersede the previous one."""
        with self._db.session() as sess:
            source_row = sess.scalar(
                select(DataSourceRow).where(
                    DataSourceRow.workspace_id == workspace_id,
                    DataSourceRow.id == source_id,
                )
            )
            if source_row is None:
                raise NotFoundError("Data source not found.", details={"source_id": source_id})

            target = sess.scalar(
                select(SnapshotRow).where(
                    SnapshotRow.workspace_id == workspace_id,
                    SnapshotRow.source_id == source_id,
                    SnapshotRow.id == snapshot_id,
                )
            )
            if target is None:
                raise NotFoundError("Snapshot not found.", details={"snapshot_id": snapshot_id})
            if target.status == SnapshotStatus.FAILED.value:
                raise ConflictError("Cannot activate a FAILED snapshot.")

            now = _utcnow()
            sess.execute(
                update(SnapshotRow)
                .where(
                    SnapshotRow.workspace_id == workspace_id,
                    SnapshotRow.source_id == source_id,
                    SnapshotRow.status == SnapshotStatus.ACTIVE.value,
                    SnapshotRow.id != snapshot_id,
                )
                .values(status=SnapshotStatus.SUPERSEDED.value)
            )
            target.status = SnapshotStatus.ACTIVE.value
            target.activated_at = now
            source_row.active_snapshot_id = target.id
            source_row.updated_at = now
            sess.flush()

            return CatalogSnapshot(
                id=target.id,
                workspace_id=target.workspace_id,
                source_id=target.source_id,
                scan_run_id=target.scan_run_id,
                version_number=target.version_number,
                status=SnapshotStatus.ACTIVE,
                provider_server_version=target.provider_server_version,
                content_hash=target.content_hash,
                object_count=target.object_count,
                column_count=target.column_count,
                created_at=_as_utc(target.created_at) or _utcnow(),
                activated_at=_as_utc(target.activated_at),
            )


class SQLDiffRepository:
    def __init__(self, db: MetadataDatabase) -> None:
        self._db = db

    def save(self, diff: SnapshotDiff) -> SnapshotDiff:
        with self._db.session() as sess:
            existing = sess.scalar(
                select(SnapshotDiffRow).where(
                    SnapshotDiffRow.workspace_id == diff.workspace_id,
                    SnapshotDiffRow.base_snapshot_id == diff.base_snapshot_id,
                    SnapshotDiffRow.target_snapshot_id == diff.target_snapshot_id,
                )
            )
            if existing is not None:
                return SnapshotDiff.model_validate(existing.payload_json)
            row = SnapshotDiffRow(
                id=diff.id,
                workspace_id=diff.workspace_id,
                source_id=diff.source_id,
                base_snapshot_id=diff.base_snapshot_id,
                target_snapshot_id=diff.target_snapshot_id,
                payload_json=diff.model_dump(mode="json"),
                created_at=diff.created_at,
            )
            sess.add(row)
            sess.flush()
            return diff

    def get_between(
        self, workspace_id: str, base_snapshot_id: str, target_snapshot_id: str
    ) -> SnapshotDiff | None:
        with self._db.session() as sess:
            row = sess.scalar(
                select(SnapshotDiffRow).where(
                    SnapshotDiffRow.workspace_id == workspace_id,
                    SnapshotDiffRow.base_snapshot_id == base_snapshot_id,
                    SnapshotDiffRow.target_snapshot_id == target_snapshot_id,
                )
            )
            return SnapshotDiff.model_validate(row.payload_json) if row else None


class SQLScanJobRepository:
    def __init__(self, db: MetadataDatabase) -> None:
        self._db = db

    def enqueue(self, job: ScanJob) -> ScanJob:
        with self._db.session() as sess:
            row = ScanJobRow(
                id=job.id,
                workspace_id=job.workspace_id,
                source_id=job.source_id,
                status=job.status.value,
                trigger=job.trigger,
                scan_run_id=job.scan_run_id,
                error_message=job.error_message,
                created_at=job.created_at,
            )
            sess.add(row)
            sess.flush()
            return _to_job(row)

    def claim_next(self) -> ScanJob | None:
        with self._db.session() as sess:
            stmt = (
                select(ScanJobRow)
                .where(ScanJobRow.status == JobStatus.QUEUED.value)
                .order_by(asc(ScanJobRow.created_at))
                .limit(1)
            )
            if sess.bind and sess.bind.dialect.name == "postgresql":
                stmt = stmt.with_for_update(skip_locked=True)
            row = sess.scalar(stmt)
            if row is None:
                return None
            row.status = JobStatus.RUNNING.value
            row.started_at = _utcnow()
            sess.flush()
            return _to_job(row)

    def complete(
        self,
        job_id: str,
        status: JobStatus,
        *,
        scan_run_id: str | None = None,
        error_message: str | None = None,
    ) -> ScanJob:
        with self._db.session() as sess:
            row = sess.get(ScanJobRow, job_id)
            if row is None:
                raise NotFoundError("Scan job not found.", details={"job_id": job_id})
            row.status = status.value
            row.scan_run_id = scan_run_id
            row.error_message = error_message
            row.finished_at = _utcnow()
            sess.flush()
            return _to_job(row)

    def list_by_source(self, workspace_id: str, source_id: str, limit: int = 50) -> list[ScanJob]:
        with self._db.session() as sess:
            rows = sess.scalars(
                select(ScanJobRow)
                .where(
                    ScanJobRow.workspace_id == workspace_id,
                    ScanJobRow.source_id == source_id,
                )
                .order_by(desc(ScanJobRow.created_at))
                .limit(limit)
            ).all()
            return [_to_job(r) for r in rows]


class SQLReferenceModelRepository:
    def __init__(self, db: MetadataDatabase) -> None:
        self._db = db

    def save_version(self, model: ReferenceModelVersion) -> ReferenceModelVersion:
        with self._db.session() as sess:
            dup = sess.scalar(
                select(ReferenceModelVersionRow).where(
                    ReferenceModelVersionRow.workspace_id == model.workspace_id,
                    ReferenceModelVersionRow.model_id == model.model_id,
                    ReferenceModelVersionRow.version == model.version,
                )
            )
            if dup is not None:
                raise ConflictError(
                    f"Reference model '{model.model_id}' version '{model.version}' already exists."
                )
            row = ReferenceModelVersionRow(
                id=model.id,
                workspace_id=model.workspace_id,
                model_id=model.model_id,
                version=model.version,
                domain=model.domain,
                description=model.description,
                content_hash=model.content_hash,
                concepts_json=[c.model_dump(mode="json") for c in model.concepts],
                created_at=model.created_at,
            )
            sess.add(row)
            sess.flush()
            return model

    def get_version(
        self, workspace_id: str, model_version_id: str
    ) -> ReferenceModelVersion | None:
        with self._db.session() as sess:
            row = sess.scalar(
                select(ReferenceModelVersionRow).where(
                    ReferenceModelVersionRow.workspace_id == workspace_id,
                    ReferenceModelVersionRow.id == model_version_id,
                )
            )
            if row is None:
                return None
            return ReferenceModelVersion(
                id=row.id,
                workspace_id=row.workspace_id,
                model_id=row.model_id,
                version=row.version,
                domain=row.domain,
                description=row.description,
                content_hash=row.content_hash,
                concepts=tuple(ConceptDef.model_validate(c) for c in (row.concepts_json or [])),
                created_at=_as_utc(row.created_at) or _utcnow(),
            )

    def list_versions(self, workspace_id: str) -> list[ReferenceModelVersion]:
        with self._db.session() as sess:
            rows = sess.scalars(
                select(ReferenceModelVersionRow)
                .where(ReferenceModelVersionRow.workspace_id == workspace_id)
                .order_by(desc(ReferenceModelVersionRow.created_at))
            ).all()
            return [
                ReferenceModelVersion(
                    id=r.id,
                    workspace_id=r.workspace_id,
                    model_id=r.model_id,
                    version=r.version,
                    domain=r.domain,
                    description=r.description,
                    content_hash=r.content_hash,
                    concepts=tuple(ConceptDef.model_validate(c) for c in (r.concepts_json or [])),
                    created_at=_as_utc(r.created_at) or _utcnow(),
                )
                for r in rows
            ]

    def save_candidates(self, candidates: list[MappingCandidate]) -> list[MappingCandidate]:
        if not candidates:
            return []
        with self._db.session() as sess:
            for cand in candidates:
                sess.add(
                    MappingCandidateRow(
                        id=cand.id,
                        workspace_id=cand.workspace_id,
                        source_id=cand.source_id,
                        snapshot_id=cand.snapshot_id,
                        reference_model_version_id=cand.reference_model_version_id,
                        schema_name=cand.schema_name,
                        object_name=cand.object_name,
                        column_name=cand.column_name,
                        column_id=cand.column_id,
                        column_hash=cand.column_hash,
                        concept_id=cand.concept_id,
                        concept_name=cand.concept_name,
                        confidence=cand.confidence,
                        status=cand.status.value,
                        review_reason=cand.review_reason,
                        created_at=cand.created_at,
                        updated_at=cand.updated_at,
                    )
                )
            sess.flush()
            for cand in candidates:
                for ev in cand.evidence:
                    sess.add(
                        MappingEvidenceRow(
                            id=ev.id,
                            candidate_id=cand.id,
                            rule_name=ev.rule_name,
                            signal_type=ev.signal_type,
                            weight=ev.weight,
                            detail=ev.detail,
                            created_at=ev.created_at,
                        )
                    )
            sess.flush()
            return candidates

    def _hydrate_candidates(
        self, sess: Session, rows: list[MappingCandidateRow]
    ) -> list[MappingCandidate]:
        if not rows:
            return []
        ids = [r.id for r in rows]
        ev_map: dict[str, list[MappingEvidence]] = {cid: [] for cid in ids}
        for ev in sess.scalars(
            select(MappingEvidenceRow)
            .where(MappingEvidenceRow.candidate_id.in_(ids))
            .order_by(asc(MappingEvidenceRow.created_at))
        ):
            ev_map[ev.candidate_id].append(
                MappingEvidence(
                    id=ev.id,
                    candidate_id=ev.candidate_id,
                    rule_name=ev.rule_name,
                    signal_type=ev.signal_type,
                    weight=ev.weight,
                    detail=ev.detail,
                    created_at=_as_utc(ev.created_at) or _utcnow(),
                )
            )
        return [
            MappingCandidate(
                id=r.id,
                workspace_id=r.workspace_id,
                source_id=r.source_id,
                snapshot_id=r.snapshot_id,
                reference_model_version_id=r.reference_model_version_id,
                schema_name=r.schema_name,
                object_name=r.object_name,
                column_name=r.column_name,
                column_id=r.column_id,
                column_hash=r.column_hash,
                concept_id=r.concept_id,
                concept_name=r.concept_name,
                confidence=r.confidence,
                status=MappingStatus(r.status),
                review_reason=r.review_reason,
                evidence=tuple(ev_map[r.id]),
                created_at=_as_utc(r.created_at) or _utcnow(),
                updated_at=_as_utc(r.updated_at) or _utcnow(),
            )
            for r in rows
        ]

    def get_candidate(self, workspace_id: str, candidate_id: str) -> MappingCandidate | None:
        with self._db.session() as sess:
            row = sess.scalar(
                select(MappingCandidateRow).where(
                    MappingCandidateRow.workspace_id == workspace_id,
                    MappingCandidateRow.id == candidate_id,
                )
            )
            return self._hydrate_candidates(sess, [row])[0] if row else None

    def list_candidates(
        self,
        workspace_id: str,
        *,
        source_id: str | None = None,
        snapshot_id: str | None = None,
        model_version_id: str | None = None,
        status: MappingStatus | None = None,
        limit: int = 200,
    ) -> list[MappingCandidate]:
        with self._db.session() as sess:
            stmt = select(MappingCandidateRow).where(
                MappingCandidateRow.workspace_id == workspace_id
            )
            if source_id:
                stmt = stmt.where(MappingCandidateRow.source_id == source_id)
            if snapshot_id:
                stmt = stmt.where(MappingCandidateRow.snapshot_id == snapshot_id)
            if model_version_id:
                stmt = stmt.where(
                    MappingCandidateRow.reference_model_version_id == model_version_id
                )
            if status:
                stmt = stmt.where(MappingCandidateRow.status == status.value)
            rows = sess.scalars(
                stmt.order_by(
                    asc(MappingCandidateRow.object_name),
                    asc(MappingCandidateRow.column_name),
                    desc(MappingCandidateRow.confidence),
                ).limit(limit)
            ).all()
            return self._hydrate_candidates(sess, list(rows))

    def update_candidate(self, candidate: MappingCandidate) -> MappingCandidate:
        with self._db.session() as sess:
            row = sess.scalar(
                select(MappingCandidateRow).where(
                    MappingCandidateRow.workspace_id == candidate.workspace_id,
                    MappingCandidateRow.id == candidate.id,
                )
            )
            if row is None:
                raise NotFoundError(
                    "Mapping candidate not found.", details={"candidate_id": candidate.id}
                )
            row.concept_id = candidate.concept_id
            row.concept_name = candidate.concept_name
            row.confidence = candidate.confidence
            row.status = candidate.status.value
            row.review_reason = candidate.review_reason
            row.updated_at = _utcnow()
            sess.flush()
            return self._hydrate_candidates(sess, [row])[0]

    def add_review_decision(self, decision: ReviewDecision) -> ReviewDecision:
        with self._db.session() as sess:
            row = ReviewDecisionRow(
                id=decision.id,
                workspace_id=decision.workspace_id,
                candidate_id=decision.candidate_id,
                reviewer=decision.reviewer,
                action=decision.action.value,
                new_concept_id=decision.new_concept_id,
                rationale=decision.rationale,
                created_at=decision.created_at,
            )
            sess.add(row)
            sess.flush()
            return decision

    def list_review_decisions(
        self, workspace_id: str, candidate_id: str
    ) -> list[ReviewDecision]:
        with self._db.session() as sess:
            rows = sess.scalars(
                select(ReviewDecisionRow)
                .where(
                    ReviewDecisionRow.workspace_id == workspace_id,
                    ReviewDecisionRow.candidate_id == candidate_id,
                )
                .order_by(asc(ReviewDecisionRow.created_at))
            ).all()
            return [
                ReviewDecision(
                    id=r.id,
                    workspace_id=r.workspace_id,
                    candidate_id=r.candidate_id,
                    reviewer=r.reviewer,
                    action=ReviewAction(r.action),
                    new_concept_id=r.new_concept_id,
                    rationale=r.rationale,
                    created_at=_as_utc(r.created_at) or _utcnow(),
                )
                for r in rows
            ]
