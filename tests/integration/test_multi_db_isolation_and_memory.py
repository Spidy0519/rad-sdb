"""Integration tests for INFORMATION_SCHEMA guard fix, multi-DB isolation, and AI memory."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from rad_sdb.agent.sql_guard import validate_read_only_sql
from rad_sdb.apps.api.main import build_container, create_app
from rad_sdb.connectors.registry import ConnectorRegistry
from rad_sdb.core.config import Settings
from rad_sdb.metadata.models import (
    CatalogSnapshot,
    ColumnDef,
    ObjectType,
    SchemaObject,
    SnapshotStatus,
)


def _create_sqlite_db(path: Path, ddl: str) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(ddl)
        conn.commit()
    finally:
        conn.close()
    return path


def test_sql_guard_allows_information_schema_and_blocks_internal_udb() -> None:
    snap = CatalogSnapshot(
        id="snap_sys",
        workspace_id="ws_1",
        source_id="src_1",
        scan_run_id="run_1",
        version_number=1,
        status=SnapshotStatus.ACTIVE,
        content_hash="abc",
        object_count=1,
        column_count=2,
        objects=(
            SchemaObject(
                id="obj_1",
                snapshot_id="snap_sys",
                schema_name="school_db",
                name="students",
                object_type=ObjectType.TABLE,
                content_hash="h1",
                columns=(
                    ColumnDef(id="c1", name="id", data_type="INT", normalized_type="int", ordinal_position=1, is_primary_key=True),
                    ColumnDef(id="c2", name="full_name", data_type="VARCHAR(100)", normalized_type="string", ordinal_position=2),
                ),
            ),
        ),
    )

    # Previously failed with: Table 'TABLES' does not exist in pinned snapshot
    ok_tables = validate_read_only_sql(
        "SELECT table_name FROM INFORMATION_SCHEMA.TABLES WHERE table_schema = 'school_db'",
        snap,
        dialect="mysql",
        max_rows=50,
    )
    assert ok_tables.valid, f"Expected INFORMATION_SCHEMA.TABLES allowed, got: {ok_tables.reasons}"

    ok_cols = validate_read_only_sql(
        "SELECT c.column_name FROM information_schema.columns c WHERE c.table_schema = 'school_db'",
        snap,
        dialect="mysql",
        max_rows=50,
    )
    assert ok_cols.valid, f"Expected information_schema.columns allowed, got: {ok_cols.reasons}"

    # SQL Server (tsql) dialect supported (explicit TOP capped at max_rows)
    ok_mssql = validate_read_only_sql(
        "SELECT TOP 9999 id, full_name FROM students",
        snap,
        dialect="mssql",
        max_rows=25,
    )
    assert ok_mssql.valid
    assert "TOP 25" in ok_mssql.normalized_sql.upper()

    # Internal metadata tables remain strictly blocked
    blocked = validate_read_only_sql("SELECT * FROM _udb_snapshots", snap, dialect="mysql", max_rows=50)
    assert not blocked.valid

    # mssql registered dynamically in ConnectorRegistry
    assert "mssql" in ConnectorRegistry().supported_providers()


def test_multi_database_snapshot_and_ai_memory_isolation(tmp_path: Path) -> None:
    db_a = _create_sqlite_db(
        tmp_path / "school_a.db",
        """
        CREATE TABLE students (student_id INTEGER PRIMARY KEY, name TEXT, status TEXT);
        INSERT INTO students VALUES (1, 'Alice', 'active'), (2, 'Bob', 'inactive');
        """,
    )
    db_b = _create_sqlite_db(
        tmp_path / "shop_b.db",
        """
        CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer TEXT, total REAL);
        INSERT INTO orders VALUES (10, 'Carol', 99.5);
        """,
    )

    cfg = Settings(
        storage_mode="in_db",
        connections_registry_path=str(tmp_path / "connections.json"),
        auto_detect_schema_drift=True,
        drift_check_ttl_seconds=0.0,
        ai_env_path=None,
        ai_config_path=None,
        default_workspace_id="ws_multi",
    )
    container = build_container(cfg)
    app = create_app(cfg, container=container)
    client = TestClient(app)

    try:
        src_a = client.post(
            "/api/v1/sources",
            json={"name": "school-a", "provider": "sqlite", "database_name": str(db_a)},
        ).json()["id"]
        src_b = client.post(
            "/api/v1/sources",
            json={"name": "shop-b", "provider": "sqlite", "database_name": str(db_b)},
        ).json()["id"]

        snap_a1 = client.post(f"/api/v1/sources/{src_a}/scans", json={}).json()["snapshot"]["id"]
        snap_b1 = client.post(f"/api/v1/sources/{src_b}/scans", json={}).json()["snapshot"]["id"]
        assert snap_a1 != snap_b1

        # Cross-database snapshot pinning MUST be rejected
        cross = client.post(
            f"/api/v1/sources/{src_b}/ask",
            json={"question": "Show orders", "snapshot_id": snap_a1, "session_id": "s1"},
        )
        assert cross.status_code == 400
        assert "does not belong" in cross.json()["error"]["message"]

        # Ask DB A -> records memory ONLY in DB A
        ans_a1 = client.post(
            f"/api/v1/sources/{src_a}/ask",
            json={"question": "Show students", "session_id": "s1"},
        ).json()
        assert ans_a1["row_count"] == 2
        assert ans_a1["memory_turns_used"] == 0

        # Follow-up in DB A sees prior turn
        ans_a2 = client.post(
            f"/api/v1/sources/{src_a}/ask",
            json={"question": "Show students again", "session_id": "s1"},
        ).json()
        assert ans_a2["memory_turns_used"] == 1

        # DB B memory MUST be completely isolated (0 turns)
        mem_b = client.get(f"/api/v1/sources/{src_b}/memory", params={"session_id": "s1"}).json()
        assert mem_b["turn_count"] == 0

        ans_b = client.post(
            f"/api/v1/sources/{src_b}/ask",
            json={"question": "Show orders", "session_id": "s1"},
        ).json()
        assert ans_b["row_count"] == 1
        assert ans_b["memory_turns_used"] == 0

        # Schema change on DB A auto-regenerates DB A Snapshot v2 without affecting DB B
        conn = sqlite3.connect(db_a)
        try:
            conn.execute("ALTER TABLE students ADD COLUMN email TEXT")
            conn.commit()
        finally:
            conn.close()

        ans_a3 = client.post(
            f"/api/v1/sources/{src_a}/ask",
            json={"question": "Show students", "session_id": "s1"},
        ).json()
        assert ans_a3["auto_rescanned"] is True
        assert ans_a3["pinned_snapshot_id"] != snap_a1

        snaps_b = client.get(f"/api/v1/sources/{src_b}/snapshots").json()
        assert len(snaps_b) == 1 and snaps_b[0]["id"] == snap_b1

        # Verify threaded chat history stored inside DB A (_udb_chat_sessions / _udb_chat_turns)
        chats_a = client.get(f"/api/v1/sources/{src_a}/chats").json()
        assert len(chats_a) == 1
        assert chats_a[0]["id"] == "s1"
        assert chats_a[0]["turn_count"] >= 2

        # Start a SECOND independent thread inside DB A
        t2 = client.post(f"/api/v1/sources/{src_a}/chats", json={"title": "Second Chat"})
        assert t2.status_code == 201
        t2_id = t2.json()["id"]
        client.post(
            f"/api/v1/sources/{src_a}/ask",
            json={"question": "hello", "session_id": t2_id},
        )
        chats_a2 = client.get(f"/api/v1/sources/{src_a}/chats").json()
        assert len(chats_a2) == 2

        # Rename & delete thread 2 cleanly without affecting thread 1
        ren = client.patch(
            f"/api/v1/sources/{src_a}/chats/{t2_id}",
            json={"title": "Greeting Thread"},
        )
        assert ren.status_code == 200
        assert ren.json()["title"] == "Greeting Thread"
        loaded_t2 = client.get(f"/api/v1/sources/{src_a}/chats/{t2_id}").json()
        assert loaded_t2["turn_count"] == 1
        assert client.delete(f"/api/v1/sources/{src_a}/chats/{t2_id}").status_code == 200
        assert len(client.get(f"/api/v1/sources/{src_a}/chats").json()) == 1

        # DB B threads are completely isolated
        chats_b = client.get(f"/api/v1/sources/{src_b}/chats").json()
        assert len(chats_b) == 1 and chats_b[0]["id"] == "s1"

        # Deleting DB A clears its isolated memory cleanly
        assert client.delete(f"/api/v1/sources/{src_a}").status_code == 200
        assert app.state.ai_memory.get_history("ws_multi", src_a, "s1") == []
        assert len(app.state.ai_memory.get_history("ws_multi", src_b, "s1")) == 1
    finally:
        container.dispose()
