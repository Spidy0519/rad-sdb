"""Unit tests for structural diffing and uncertain rename candidate detection."""

from __future__ import annotations

from rad_sdb.metadata.diff import diff_snapshots
from rad_sdb.metadata.hashing import hash_column, hash_object
from rad_sdb.metadata.models import (
    CatalogSnapshot,
    ColumnDef,
    ObjectType,
    SchemaObject,
    SnapshotStatus,
)


def _snap(snap_id: str, ver: int, col_name: str, extra_col: str | None = None) -> CatalogSnapshot:
    cols = [
        ColumnDef(
            id=f"c1_{ver}",
            name="id",
            ordinal_position=1,
            data_type="INTEGER",
            normalized_type="integer",
            nullable=False,
            is_primary_key=True,
            content_hash=hash_column(
                name="id",
                normalized_type="integer",
                nullable=False,
                default_expr=None,
                is_primary_key=True,
                comment=None,
                enum_values=(),
            ),
        ),
        ColumnDef(
            id=f"c2_{ver}",
            name=col_name,
            ordinal_position=2,
            data_type="VARCHAR(100)",
            normalized_type="varchar",
            nullable=True,
            is_primary_key=False,
            content_hash=hash_column(
                name=col_name,
                normalized_type="varchar",
                nullable=True,
                default_expr=None,
                is_primary_key=False,
                comment=None,
                enum_values=(),
            ),
        ),
    ]
    if extra_col:
        cols.append(
            ColumnDef(
                id=f"c3_{ver}",
                name=extra_col,
                ordinal_position=3,
                data_type="INTEGER",
                normalized_type="integer",
                nullable=True,
                is_primary_key=False,
                content_hash=hash_column(
                    name=extra_col,
                    normalized_type="integer",
                    nullable=True,
                    default_expr=None,
                    is_primary_key=False,
                    comment=None,
                    enum_values=(),
                ),
            )
        )
    obj = SchemaObject(
        id=f"o_{ver}",
        schema_name="main",
        name="students",
        object_type=ObjectType.TABLE,
        columns=tuple(cols),
        content_hash=hash_object(
            schema_name="main",
            name="students",
            object_type="table",
            comment=None,
            column_hashes=[c.content_hash for c in cols],
            constraint_hashes=[],
            index_hashes=[],
        ),
    )
    return CatalogSnapshot(
        id=snap_id,
        workspace_id="ws_1",
        source_id="src_1",
        scan_run_id=f"run_{ver}",
        version_number=ver,
        status=SnapshotStatus.ACTIVE,
        content_hash=obj.content_hash,
        object_count=1,
        column_count=len(cols),
        objects=(obj,),
    )


def test_detects_added_column_and_uncertain_rename() -> None:
    s1 = _snap("snap_1", 1, "email_addr")
    s2 = _snap("snap_2", 2, "email_address", extra_col="admission_year")

    diff = diff_snapshots(s1, s2)
    assert diff.has_changes
    assert len(diff.object_changes) == 1
    col_changes = {c.column_name: c.change_type.value for c in diff.object_changes[0].column_changes}
    assert col_changes["email_addr"] == "removed"
    assert col_changes["email_address"] == "added"
    assert col_changes["admission_year"] == "added"

    assert diff.rename_candidates
    top = diff.rename_candidates[0]
    assert top.old_name == "email_addr"
    assert top.new_name == "email_address"
    assert top.certainty == "uncertain"
