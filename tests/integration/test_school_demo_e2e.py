"""End-to-end acceptance test matching Section 7 (synthetic school database)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from tests.conftest import EDUCATION_MODEL_YAML, SCHOOL_MIGRATE_SQL

from rad_sdb.connectors.registry import ConnectorRegistry
from rad_sdb.core.ids import new_id
from rad_sdb.intelligence.context_builder import build_context_packet
from rad_sdb.intelligence.join_graph import build_join_graph
from rad_sdb.metadata.activation import execute_scan_and_activate, rollback_snapshot
from rad_sdb.metadata.models import (
    DataSource,
    ProviderType,
    ScanRunStatus,
    SnapshotStatus,
    Workspace,
)
from rad_sdb.reference_model.loader import build_model_version, load_reference_model_file
from rad_sdb.reference_model.matcher import match_snapshot
from rad_sdb.reference_model.models import MappingStatus, ReviewAction
from rad_sdb.reference_model.review import apply_review_decision, revalidate_mappings_for_snapshot
from rad_sdb.storage.database import MetadataDatabase
from rad_sdb.storage.repositories import (
    SQLDataSourceRepository,
    SQLDiffRepository,
    SQLReferenceModelRepository,
    SQLScanRunRepository,
    SQLSnapshotRepository,
    SQLWorkspaceRepository,
)


def test_full_school_demo_lifecycle(school_sqlite_db: Path, tmp_path: Path) -> None:
    meta_db = MetadataDatabase(f"sqlite:///{(tmp_path / 'metadata.db').as_posix()}")
    meta_db.create_schema()

    ws_repo = SQLWorkspaceRepository(meta_db)
    src_repo = SQLDataSourceRepository(meta_db)
    run_repo = SQLScanRunRepository(meta_db)
    snap_repo = SQLSnapshotRepository(meta_db)
    diff_repo = SQLDiffRepository(meta_db)
    rm_repo = SQLReferenceModelRepository(meta_db)
    registry = ConnectorRegistry()

    ws = ws_repo.create(Workspace(id="ws_school", name="School Demo"))
    src = src_repo.create(
        DataSource(
            id=new_id("src"),
            workspace_id=ws.id,
            name="school-sqlite",
            provider=ProviderType.SQLITE,
            database_name=str(school_sqlite_db),
        )
    )

    # 1. Scan v1 -> immutable ACTIVE snapshot
    run1, snap1 = execute_scan_and_activate(
        workspace_id=ws.id,
        source_id=src.id,
        source_repo=src_repo,
        run_repo=run_repo,
        snapshot_repo=snap_repo,
        diff_repo=diff_repo,
        registry=registry,
    )
    assert run1.status == ScanRunStatus.SUCCEEDED
    assert snap1 is not None and snap1.status == SnapshotStatus.ACTIVE
    assert snap1.version_number == 1

    full_snap1 = snap_repo.get(ws.id, snap1.id, include_objects=True)
    assert full_snap1 is not None
    obj_names = {o.name for o in full_snap1.objects}
    assert {"students", "subjects", "exam_results", "fee_details", "student_exam_summary"}.issubset(
        obj_names
    )

    # 2. Import Education Reference Model & distinguish the 4 ambiguous meanings
    doc = load_reference_model_file(EDUCATION_MODEL_YAML)
    rm_ver = rm_repo.save_version(build_model_version(ws.id, doc))
    candidates = match_snapshot(full_snap1, rm_ver)
    rm_repo.save_candidates(candidates)

    by_col = {(c.object_name, c.column_name): c for c in candidates}
    assert by_col[("students", "grade")].concept_id == "academic_standard"
    assert by_col[("students", "class")].concept_id == "section"
    assert by_col[("exam_results", "grade")].concept_id == "exam_result_grade"
    assert by_col[("fee_details", "class")].concept_id == "fee_category"

    # Separate evidence records exist and none are silently auto-approved
    for key in [
        ("students", "grade"),
        ("students", "class"),
        ("exam_results", "grade"),
        ("fee_details", "class"),
    ]:
        cand = by_col[key]
        assert cand.status == MappingStatus.NEEDS_REVIEW
        assert len(cand.evidence) >= 2
        approved, decision = apply_review_decision(
            repo=rm_repo,
            workspace_id=ws.id,
            candidate_id=cand.id,
            reviewer="data_steward",
            action=ReviewAction.APPROVE,
            rationale="Confirmed against school data dictionary",
        )
        assert approved.status == MappingStatus.APPROVED
        assert decision.action == ReviewAction.APPROVE

    # Trusted context exposes approved meanings & flags overlapping column terms
    all_cands = rm_repo.list_candidates(ws.id, snapshot_id=snap1.id)
    ctx = build_context_packet(full_snap1, all_cands, reference_model_version_id=rm_ver.id)
    assert "grade" in ctx.ambiguous_terms
    assert set(ctx.ambiguous_terms["grade"]) == {"academic_standard", "exam_result_grade"}
    assert "class" in ctx.ambiguous_terms
    assert set(ctx.ambiguous_terms["class"]) == {"fee_category", "section"}

    graph = build_join_graph(full_snap1)
    join_path = graph.shortest_join_path("main.students", "main.exam_results")
    assert len(join_path) == 1

    # 3. Evolve schema (add column) & rescan -> snapshot v2 + diff
    conn = sqlite3.connect(school_sqlite_db)
    try:
        conn.executescript(SCHOOL_MIGRATE_SQL.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()

    run2, snap2 = execute_scan_and_activate(
        workspace_id=ws.id,
        source_id=src.id,
        source_repo=src_repo,
        run_repo=run_repo,
        snapshot_repo=snap_repo,
        diff_repo=diff_repo,
        registry=registry,
    )
    assert run2.status == ScanRunStatus.SUCCEEDED
    assert snap2 is not None and snap2.version_number == 2
    diff = diff_repo.get_between(ws.id, snap1.id, snap2.id)
    assert diff is not None and diff.has_changes
    student_change = next(o for o in diff.object_changes if o.object_name == "students")
    assert any(
        cc.column_name == "admission_year" and cc.change_type.value == "added"
        for cc in student_change.column_changes
    )

    # Revalidation leaves unchanged approved columns approved
    full_snap2 = snap_repo.get(ws.id, snap2.id, include_objects=True)
    assert full_snap2 is not None
    stale = revalidate_mappings_for_snapshot(
        repo=rm_repo, workspace_id=ws.id, source_id=src.id, new_snapshot=full_snap2
    )
    assert stale == []

    # 4. Failed scan NEVER replaces the last known good active snapshot
    broken = src_repo.get(ws.id, src.id)
    assert broken is not None
    src_repo.update(broken.model_copy(update={"database_name": str(tmp_path / "missing.db")}))
    failed_run, failed_snap = execute_scan_and_activate(
        workspace_id=ws.id,
        source_id=src.id,
        source_repo=src_repo,
        run_repo=run_repo,
        snapshot_repo=snap_repo,
        diff_repo=diff_repo,
        registry=registry,
    )
    assert failed_run.status == ScanRunStatus.FAILED
    assert failed_snap is None
    after_fail = src_repo.get(ws.id, src.id)
    assert after_fail is not None and after_fail.active_snapshot_id == snap2.id

    # 5. Rollback to v1 atomically restores v1 as ACTIVE
    rolled = rollback_snapshot(
        workspace_id=ws.id,
        source_id=src.id,
        target_snapshot_id=snap1.id,
        snapshot_repo=snap_repo,
    )
    assert rolled.status == SnapshotStatus.ACTIVE
    assert snap_repo.get(ws.id, snap2.id, include_objects=False).status == SnapshotStatus.SUPERSEDED  # type: ignore[union-attr]
    meta_db.dispose()
