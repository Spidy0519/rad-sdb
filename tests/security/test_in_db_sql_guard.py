"""Security tests verifying SQLGlot AST guard blocks internal _udb_* / udb_meta tables."""

from __future__ import annotations

from rad_sdb.agent.sql_guard import validate_read_only_sql
from rad_sdb.metadata.models import (
    CatalogSnapshot,
    ColumnDef,
    ObjectType,
    SchemaObject,
    SnapshotStatus,
)


def _snapshot() -> CatalogSnapshot:
    return CatalogSnapshot(
        id="snap_sec",
        workspace_id="ws_sec",
        source_id="src_sec",
        scan_run_id="run_sec",
        version_number=1,
        status=SnapshotStatus.ACTIVE,
        content_hash="abc",
        object_count=1,
        column_count=2,
        objects=(
            SchemaObject(
                id="obj_1",
                snapshot_id="snap_sec",
                schema_name="main",
                name="students",
                object_type=ObjectType.TABLE,
                content_hash="h1",
                columns=(
                    ColumnDef(id="col_1", name="student_id", data_type="INTEGER", normalized_type="int", ordinal_position=1, is_primary_key=True),
                    ColumnDef(id="col_2", name="full_name", data_type="TEXT", normalized_type="string", ordinal_position=2),
                ),
            ),
        ),
    )


def test_sql_guard_blocks_internal_udb_metadata_tables() -> None:
    snap = _snapshot()
    blocked_queries = [
        "SELECT * FROM _udb_snapshots",
        "SELECT * FROM _udb_mapping_candidates",
        "SELECT * FROM _udb_schema_fingerprints",
        "SELECT * FROM _udb_search_index",
        "SELECT * FROM udb_meta._udb_snapshots",
        "SELECT * FROM main._udb_data_sources",
        "SELECT s.student_id FROM students s JOIN _udb_workspaces w ON 1=1",
    ]
    for sql in blocked_queries:
        res = validate_read_only_sql(sql, snap, dialect="sqlite", max_rows=50)
        assert not res.valid, f"Internal metadata query MUST be blocked: {sql}"
        assert any("_udb_" in r or "udb_meta" in r or "internal" in r.lower() for r in res.reasons)

    # Normal business table query remains allowed
    ok = validate_read_only_sql("SELECT student_id, full_name FROM students", snap, dialect="sqlite", max_rows=50)
    assert ok.valid
