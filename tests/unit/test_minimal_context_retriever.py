"""Unit/integration test for SQL-side _udb_search_index minimal-token AI context retrieval."""

from __future__ import annotations

from pathlib import Path

from rad_sdb.core.secrets import DefaultSecretResolver
from rad_sdb.intelligence.context_builder import build_context_packet, extract_query_tokens
from rad_sdb.metadata.models import (
    CatalogSnapshot,
    ColumnDef,
    DataSource,
    ObjectType,
    ProviderType,
    SchemaObject,
    SnapshotStatus,
    Workspace,
)
from rad_sdb.storage.in_db_manager import InDBCatalogManager


def _build_large_snapshot(table_count: int = 200) -> CatalogSnapshot:
    objs: list[SchemaObject] = []
    # Real target table mirroring erp_db
    objs.append(
        SchemaObject(
            id="obj_hr_emp",
            snapshot_id="snap_big",
            schema_name="main",
            name="hr_employees",
            object_type=ObjectType.TABLE,
            content_hash="h_hr",
            columns=(
                ColumnDef(id="hr_c1", name="id", data_type="BIGINT", normalized_type="int", ordinal_position=1, is_primary_key=True),
                ColumnDef(id="hr_c2", name="emp_code", data_type="VARCHAR(32)", normalized_type="string", ordinal_position=2),
                ColumnDef(id="hr_c3", name="employee_no", data_type="VARCHAR(32)", normalized_type="string", ordinal_position=3),
                ColumnDef(id="hr_c4", name="full_name", data_type="VARCHAR(120)", normalized_type="string", ordinal_position=4),
                ColumnDef(id="hr_c5", name="department_id", data_type="BIGINT", normalized_type="int", ordinal_position=5),
            ),
        )
    )
    for i in range(1, table_count):
        objs.append(
            SchemaObject(
                id=f"obj_{i}",
                snapshot_id="snap_big",
                schema_name="main",
                name=f"fin_ledger_entry_{i:03d}",
                object_type=ObjectType.TABLE,
                content_hash=f"h_{i}",
                columns=(
                    ColumnDef(id=f"f{i}_c1", name="id", data_type="BIGINT", normalized_type="int", ordinal_position=1, is_primary_key=True),
                    ColumnDef(id=f"f{i}_c2", name="voucher_no", data_type="VARCHAR(40)", normalized_type="string", ordinal_position=2),
                    ColumnDef(id=f"f{i}_c3", name="amount_total", data_type="DECIMAL(12,2)", normalized_type="decimal", ordinal_position=3),
                    ColumnDef(id=f"f{i}_c4", name="posting_date", data_type="DATE", normalized_type="date", ordinal_position=4),
                    ColumnDef(id=f"f{i}_c5", name="cost_center", data_type="VARCHAR(32)", normalized_type="string", ordinal_position=5),
                ),
            )
        )
    return CatalogSnapshot(
        id="snap_big",
        workspace_id="ws_big",
        source_id="src_big",
        scan_run_id="run_big",
        version_number=1,
        status=SnapshotStatus.ACTIVE,
        content_hash="snap_hash",
        object_count=len(objs),
        column_count=sum(len(o.columns) for o in objs),
        objects=tuple(objs),
    )


def test_minimal_context_retriever_prunes_200_table_schema(tmp_path: Path) -> None:
    db_file = tmp_path / "big_source.db"
    db_file.touch()
    src = DataSource(
        id="src_big",
        workspace_id="ws_big",
        name="big-erp",
        provider=ProviderType.SQLITE,
        database_name=str(db_file),
    )
    mgr = InDBCatalogManager(DefaultSecretResolver())
    try:
        store = mgr.get_store(src)
        store.workspaces.create(Workspace(id="ws_big", name="Big"))
        snap = _build_large_snapshot(200)
        # Seed snapshot header so FK on _udb_search_index.snapshot_id passes
        from rad_sdb.metadata.models import ScanRun, ScanRunStatus

        store.runs.create(
            ScanRun(id="run_big", workspace_id="ws_big", source_id="src_big", status=ScanRunStatus.SUCCEEDED)
        )
        store.snapshots.save_staged(snap)

        indexed_rows = store.rebuild_search_index(snap, [])
        assert indexed_rows > 200

        question = "HREM-2026-00892 employee details"
        tokens = extract_query_tokens(question)
        ranked = store.search_object_ids_for_tokens("ws_big", snap.id, tokens, limit=8)
        assert ranked
        assert ranked[0][0] == "hr_employees"

        ctx = build_context_packet(
            snap,
            [],
            question=question,
            ranked_table_names=[name for name, _score in ranked],
            max_tables=8,
            max_chars=4500,
        )
        assert len(ctx.tables) <= 8
        assert ctx.tables[0].qualified_name.endswith("hr_employees")
        assert ctx.total_tables_in_snapshot == 200
        assert ctx.tokens_saved_pct > 90.0
        assert "hr_employees(" in ctx.compact_ddl
    finally:
        mgr.dispose_all()
