"""Schema scanner converting raw connector output into immutable staged snapshots."""

from __future__ import annotations

from rad_sdb.connectors.base import RawSchemaObject, SourceConnectionSpec
from rad_sdb.connectors.registry import ConnectorRegistry
from rad_sdb.core.errors import SnapshotValidationError
from rad_sdb.core.ids import new_id
from rad_sdb.core.logging import get_logger

from .hashing import (
    canonical_hash,
    hash_column,
    hash_constraint,
    hash_index,
    hash_object,
    normalize_type,
)
from .models import (
    CatalogSnapshot,
    ColumnDef,
    ConstraintDef,
    ConstraintType,
    DataSource,
    IndexDef,
    ObjectType,
    SchemaObject,
    SnapshotStatus,
)

logger = get_logger("rad_sdb.metadata.scanner")


def _is_unreadable_table_error(exc: Exception) -> bool:
    """Return True for single-table engine corruption / dropped-mid-scan errors."""
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "doesn't exist in engine",
            "(1932,",
            "(1146,",
            "doesn't exist",
            "table is marked as crashed",
            "corrupted",
        )
    )


def _to_connection_spec(source: DataSource) -> SourceConnectionSpec:
    return SourceConnectionSpec(
        provider=source.provider.value,
        database_name=source.database_name,
        host=source.host,
        port=source.port,
        username=source.username,
        secret_ref=source.secret_ref,
        include_schemas=source.include_schemas,
        exclude_schemas=source.exclude_schemas,
        extra_options=source.extra_options,
    )


def _normalize_object(raw: RawSchemaObject) -> SchemaObject:
    columns: list[ColumnDef] = []
    for col in sorted(raw.columns, key=lambda c: c.ordinal_position):
        norm_type = normalize_type(col.data_type)
        col_hash = hash_column(
            name=col.name,
            normalized_type=norm_type,
            nullable=col.nullable,
            default_expr=col.default_expr,
            is_primary_key=col.is_primary_key,
            comment=col.comment,
            enum_values=col.enum_values,
        )
        columns.append(
            ColumnDef(
                id=new_id("col"),
                name=col.name,
                ordinal_position=col.ordinal_position,
                data_type=col.data_type,
                normalized_type=norm_type,
                nullable=col.nullable,
                default_expr=col.default_expr,
                is_primary_key=col.is_primary_key,
                comment=col.comment,
                enum_values=col.enum_values,
                content_hash=col_hash,
            )
        )

    constraints: list[ConstraintDef] = []
    for con in raw.constraints:
        con_hash = hash_constraint(
            constraint_type=con.constraint_type,
            name=con.name,
            columns=con.columns,
            referred_schema=con.referred_schema,
            referred_table=con.referred_table,
            referred_columns=con.referred_columns,
            check_expr=con.check_expr,
        )
        constraints.append(
            ConstraintDef(
                id=new_id("con"),
                name=con.name,
                constraint_type=ConstraintType(con.constraint_type),
                columns=con.columns,
                referred_schema=con.referred_schema,
                referred_table=con.referred_table,
                referred_columns=con.referred_columns,
                check_expr=con.check_expr,
                content_hash=con_hash,
            )
        )

    indexes: list[IndexDef] = []
    for idx in raw.indexes:
        idx_hash = hash_index(
            name=idx.name,
            columns=idx.columns,
            unique=idx.unique,
            where_expr=idx.where_expr,
        )
        indexes.append(
            IndexDef(
                id=new_id("idx"),
                name=idx.name,
                columns=idx.columns,
                unique=idx.unique,
                where_expr=idx.where_expr,
                content_hash=idx_hash,
            )
        )

    obj_hash = hash_object(
        schema_name=raw.schema_name,
        name=raw.name,
        object_type=raw.object_type,
        comment=raw.comment,
        column_hashes=[c.content_hash for c in columns],
        constraint_hashes=[c.content_hash for c in constraints],
        index_hashes=[i.content_hash for i in indexes],
    )
    return SchemaObject(
        id=new_id("obj"),
        schema_name=raw.schema_name,
        name=raw.name,
        object_type=ObjectType(raw.object_type),
        comment=raw.comment,
        columns=tuple(columns),
        constraints=tuple(constraints),
        indexes=tuple(indexes),
        content_hash=obj_hash,
    )


def scan_source(
    source: DataSource,
    *,
    registry: ConnectorRegistry,
    scan_run_id: str,
    version_number: int,
    batch_size: int = 50,
    previous_object_count: int = 0,
    allow_empty_snapshot: bool = False,
) -> tuple[CatalogSnapshot, bool]:
    """Discover, normalize, and validate a staged immutable snapshot.

    Returns ``(snapshot, read_only_verified)``.
    Raises ``SnapshotValidationError`` if an anomalous empty scan would wipe a non-empty catalog.
    """
    connector = registry.create(_to_connection_spec(source))
    try:
        test_res = connector.test_connection()
        if not test_res.ok:
            raise SnapshotValidationError(
                f"Connection test failed: {test_res.message}",
                details={"source_id": source.id},
            )
        caps = connector.capabilities()
        schemas = connector.list_schemas()
        discovered: list[SchemaObject] = []

        for schema_name in schemas:
            entries = connector.discover_objects(schema_name)
            for start in range(0, len(entries), batch_size):
                batch = entries[start : start + batch_size]
                for obj_name, obj_type in batch:
                    try:
                        raw_obj = connector.introspect_object(schema_name, obj_name, obj_type)
                    except Exception as exc:
                        if _is_unreadable_table_error(exc):
                            logger.warning(
                                "object_introspection_skipped",
                                source_id=source.id,
                                schema_name=schema_name,
                                object_name=obj_name,
                                error=str(exc),
                            )
                            continue
                        raise
                    discovered.append(_normalize_object(raw_obj))

        discovered.sort(key=lambda o: (o.schema_name, o.name))
        if previous_object_count > 0 and not discovered and not allow_empty_snapshot:
            raise SnapshotValidationError(
                "Refusing to stage empty snapshot when previous active snapshot had objects.",
                details={
                    "source_id": source.id,
                    "previous_object_count": previous_object_count,
                },
            )

        snap_hash = canonical_hash(
            [{"q": o.qualified_name, "h": o.content_hash} for o in discovered]
        )
        snapshot = CatalogSnapshot(
            id=new_id("snap"),
            workspace_id=source.workspace_id,
            source_id=source.id,
            scan_run_id=scan_run_id,
            version_number=version_number,
            status=SnapshotStatus.STAGED,
            provider_server_version=caps.server_version or test_res.server_version,
            content_hash=snap_hash,
            object_count=len(discovered),
            column_count=sum(len(o.columns) for o in discovered),
            objects=tuple(discovered),
        )
        return snapshot, test_res.read_only_verified
    finally:
        connector.close()
