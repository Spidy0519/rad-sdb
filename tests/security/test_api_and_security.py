"""Integration tests for FastAPI /api/v1, worker queue, and workspace-scoped security."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from tests.conftest import EDUCATION_MODEL_YAML, SCHOOL_MIGRATE_SQL

from rad_sdb.apps.api.main import build_container, create_app
from rad_sdb.core.config import Settings


def _make_settings(tmp_path: Path, tokens: dict | None = None) -> Settings:
    return Settings(
        storage_mode="separate",
        allow_legacy_separate=True,
        metadata_db_url=f"sqlite:///{(tmp_path / 'api_meta.db').as_posix()}",
        default_workspace_id="ws_alpha",
        default_workspace_name="Alpha",
        api_tokens=json.dumps(tokens) if tokens else "",
    )


def test_api_v1_full_workflow_and_worker(school_sqlite_db: Path, tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    container = build_container(cfg)
    app = create_app(cfg, container=container)
    client = TestClient(app)

    assert client.get("/healthz").json() == {"status": "ok"}

    src = client.post(
        "/api/v1/sources",
        json={
            "name": "school",
            "provider": "sqlite",
            "database_name": str(school_sqlite_db),
        },
    )
    assert src.status_code == 201
    source_id = src.json()["id"]

    test_res = client.post(f"/api/v1/sources/{source_id}/test")
    assert test_res.status_code == 200
    assert test_res.json()["read_only_verified"] is True

    # Enqueue and run via worker
    enq = client.post(f"/api/v1/sources/{source_id}/scans", json={"enqueue_only": True})
    assert enq.status_code == 201
    done_job = container.worker.run_once()
    assert done_job is not None and done_job.status.value == "completed"

    snaps = client.get(f"/api/v1/sources/{source_id}/snapshots").json()
    assert len(snaps) == 1
    snap1_id = snaps[0]["id"]

    # Pagination & search
    objs = client.get(f"/api/v1/snapshots/{snap1_id}/objects", params={"limit": 2, "offset": 0}).json()
    assert objs["total"] >= 5
    assert len(objs["items"]) == 2
    assert objs["next_offset"] == 2

    hits = client.get(f"/api/v1/snapshots/{snap1_id}/search", params={"q": "grade"}).json()
    assert any(h["object_name"] == "students" and h["column_name"] == "grade" for h in hits)

    graph = client.get(f"/api/v1/snapshots/{snap1_id}/graph").json()
    assert len(graph["edges"]) >= 2

    # Import YAML model, match, review
    rm = client.post(
        "/api/v1/reference-models",
        json={"content": EDUCATION_MODEL_YAML.read_text(encoding="utf-8"), "format": "yaml"},
    )
    assert rm.status_code == 201
    model_ver_id = rm.json()["id"]

    matched = client.post(
        f"/api/v1/sources/{source_id}/match",
        json={"model_version_id": model_ver_id},
    )
    assert matched.status_code == 201
    queue = client.get("/api/v1/review-queue", params={"status": "needs_review"}).json()
    assert len(queue) == 4
    first_id = queue[0]["id"]
    dec = client.post(
        f"/api/v1/mappings/{first_id}/review",
        json={"action": "approve", "reviewer": "qa", "rationale": "Looks good"},
    )
    assert dec.status_code == 200
    assert dec.json()["candidate"]["status"] == "approved"

    # Migrate and rescan via API -> diff
    conn = sqlite3.connect(school_sqlite_db)
    conn.executescript(SCHOOL_MIGRATE_SQL.read_text(encoding="utf-8"))
    conn.commit()
    conn.close()

    res2 = client.post(f"/api/v1/sources/{source_id}/scans", json={})
    assert res2.status_code == 201
    snap2_id = res2.json()["snapshot"]["id"]
    diff = client.get(f"/api/v1/snapshots/{snap1_id}/diff/{snap2_id}").json()
    assert len(diff["object_changes"]) == 1
    container.db.dispose()


def test_cross_workspace_access_is_blocked(school_sqlite_db: Path, tmp_path: Path) -> None:
    tokens = {
        "tok_a": {"user_id": "alice", "workspace_ids": ["ws_a"], "roles": ["admin"]},
        "tok_b": {"user_id": "bob", "workspace_ids": ["ws_b"], "roles": ["admin"]},
    }
    cfg = _make_settings(tmp_path, tokens=tokens)
    container = build_container(cfg)
    app = create_app(cfg, container=container)
    client = TestClient(app)

    # Missing token rejected
    assert client.get("/api/v1/sources").status_code == 401

    # Workspace A creates source
    src_a = client.post(
        "/api/v1/sources",
        headers={"Authorization": "Bearer tok_a", "X-Workspace-Id": "ws_a"},
        json={"name": "secret-a", "provider": "sqlite", "database_name": str(school_sqlite_db)},
    )
    assert src_a.status_code == 201
    src_a_id = src_a.json()["id"]

    # Workspace B cannot spoof header for ws_a
    spoof = client.get(
        "/api/v1/sources",
        headers={"Authorization": "Bearer tok_b", "X-Workspace-Id": "ws_a"},
    )
    assert spoof.status_code == 403

    # Workspace B cannot read ws_a source by ID even within ws_b header
    leak = client.get(
        f"/api/v1/sources/{src_a_id}",
        headers={"Authorization": "Bearer tok_b", "X-Workspace-Id": "ws_b"},
    )
    assert leak.status_code == 404
    container.db.dispose()
