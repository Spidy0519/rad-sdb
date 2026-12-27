"""Integration tests for co-located in-DB metadata storage & auto drift detection (SQLite)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from tests.conftest import EDUCATION_MODEL_YAML, SCHOOL_MIGRATE_SQL

from rad_sdb.apps.api.main import build_container, create_app
from rad_sdb.core.config import Settings


def _count_rows(db_path: Path, table: str) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


def _list_tables(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
    finally:
        conn.close()


def test_in_db_metadata_co_location_self_exclusion_and_drift(
    school_sqlite_db: Path, tmp_path: Path
) -> None:
    before_student_count = _count_rows(school_sqlite_db, "students")
    before_exam_count = _count_rows(school_sqlite_db, "exam_results")
    reg_path = tmp_path / "connections.json"
    legacy_meta_path = tmp_path / "should_not_exist_metadata.db"

    cfg = Settings(
        storage_mode="in_db",
        connections_registry_path=str(reg_path),
        metadata_db_url=f"sqlite:///{legacy_meta_path.as_posix()}",
        auto_detect_schema_drift=True,
        drift_check_ttl_seconds=0.0,
        ai_env_path=None,
        ai_config_path=None,
        default_workspace_id="ws_indb",
        default_workspace_name="In-DB Workspace",
    )
    container = build_container(cfg)
    app = create_app(cfg, container=container)
    client = TestClient(app)

    try:
        # 1. Connect source -> creates _udb_* tables directly INSIDE school_sqlite_db
        resp = client.post(
            "/api/v1/sources",
            json={
                "name": "school-indb",
                "provider": "sqlite",
                "database_name": str(school_sqlite_db),
            },
        )
        assert resp.status_code == 201
        src_body = resp.json()
        source_id = src_body["id"]
        assert src_body["meta_location"].endswith(":_udb_*")
        assert not legacy_meta_path.exists()
        assert reg_path.is_file()

        tables_after_connect = _list_tables(school_sqlite_db)
        assert "_udb_snapshots" in tables_after_connect
        assert "_udb_schema_fingerprints" in tables_after_connect
        assert "_udb_search_index" in tables_after_connect

        # 2. Scan -> stores snapshot inside school_sqlite_db, excludes _udb_* self tables
        scan1 = client.post(f"/api/v1/sources/{source_id}/scans", json={})
        assert scan1.status_code == 201
        snap1_id = scan1.json()["snapshot"]["id"]

        objs = client.get(f"/api/v1/snapshots/{snap1_id}/objects", params={"limit": 100}).json()
        obj_names = {o["name"] for o in objs["items"]}
        assert {"students", "subjects", "exam_results", "fee_details"}.issubset(obj_names)
        assert not any(n.startswith("_udb_") for n in obj_names)

        # Business rows untouched
        assert _count_rows(school_sqlite_db, "students") == before_student_count
        assert _count_rows(school_sqlite_db, "exam_results") == before_exam_count

        # Import model & run matcher inside source DB
        rm = client.post(
            "/api/v1/reference-models",
            json={"content": EDUCATION_MODEL_YAML.read_text(encoding="utf-8"), "format": "yaml"},
        )
        assert rm.status_code == 201
        matched = client.post(
            f"/api/v1/sources/{source_id}/match",
            json={"model_version_id": rm.json()["id"]},
        )
        assert matched.status_code == 201
        for cand in matched.json():
            if cand["column_name"] == "grade":
                client.post(
                    f"/api/v1/mappings/{cand['id']}/review",
                    json={"action": "approve", "reviewer": "qa", "rationale": "ok"},
                )

        # 3. Ask with NO DDL change -> drift check clean, NO rescan
        ans1 = client.post(
            f"/api/v1/sources/{source_id}/ask",
            json={"question": "Show student count by academic standard and examination result grade"},
        )
        assert ans1.status_code == 200
        body1 = ans1.json()
        assert body1["drift_checked"] is True
        assert body1["auto_rescanned"] is False
        assert body1["error"] is None
        assert body1["row_count"] == 3

        # 4. Evolve DDL directly in source DB -> next /ask auto-detects drift & creates Snapshot v2
        conn = sqlite3.connect(school_sqlite_db)
        try:
            conn.executescript(SCHOOL_MIGRATE_SQL.read_text(encoding="utf-8"))
            conn.commit()
        finally:
            conn.close()

        ans2 = client.post(
            f"/api/v1/sources/{source_id}/ask",
            json={"question": "Show student count by academic standard and examination result grade"},
        )
        assert ans2.status_code == 200
        body2 = ans2.json()
        assert body2["drift_checked"] is True
        assert body2["auto_rescanned"] is True
        assert body2["pinned_snapshot_id"] != snap1_id

        snaps = client.get(f"/api/v1/sources/{source_id}/snapshots").json()
        assert len(snaps) == 2
        diff = client.get(f"/api/v1/snapshots/{snap1_id}/diff/{body2['pinned_snapshot_id']}").json()
        assert len(diff["object_changes"]) == 1

        # 5. Settings endpoint reports in_db mode
        rt = client.get("/api/v1/settings").json()
        assert rt["storage_mode"] == "in_db"
        assert rt["auto_detect_schema_drift"] is True

        # 6. Verify local connections.json holds ZERO metadata fields (only connection pointers)
        import json

        reg_entries = json.loads(reg_path.read_text(encoding="utf-8"))
        assert len(reg_entries) == 1
        assert "active_snapshot_id" not in reg_entries[0]
        assert "read_only_verified" not in reg_entries[0]
        assert "created_at" not in reg_entries[0]
        assert "updated_at" not in reg_entries[0]

        # 7. Verify GET /api/v1/sources hydrates active_snapshot_id live from the connected DB
        listed = client.get("/api/v1/sources").json()
        assert len(listed) == 1
        assert listed[0]["active_snapshot_id"] == body2["pinned_snapshot_id"]
        assert listed[0]["drift_status"] == "synced"
        assert not legacy_meta_path.exists()
    finally:
        container.dispose()
