"""Security and acceptance tests for SQLGlot AST guard, Hot-Swap AI API, and Chat."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from tests.conftest import EDUCATION_MODEL_YAML

from rad_sdb.agent.providers import HotSwapAIManager
from rad_sdb.agent.sql_guard import validate_read_only_sql
from rad_sdb.apps.api.main import build_container, create_app
from rad_sdb.core.config import Settings
from rad_sdb.core.secrets import DefaultSecretResolver
from rad_sdb.metadata.activation import execute_scan_and_activate
from rad_sdb.metadata.models import DataSource, ProviderType, Workspace
from rad_sdb.reference_model.loader import build_model_version, load_reference_model_file
from rad_sdb.reference_model.matcher import match_snapshot
from rad_sdb.reference_model.models import MappingStatus, ReviewAction
from rad_sdb.reference_model.review import apply_review_decision


def _seed_test_school_source(container, ws_id: str, db_path: Path) -> str:
    container.workspaces.create(Workspace(id=ws_id, name=ws_id))
    src = container.sources.create(
        DataSource(
            id="src_school_test",
            workspace_id=ws_id,
            name="school-test",
            provider=ProviderType.SQLITE,
            database_name=str(db_path),
        )
    )
    _run, snap = execute_scan_and_activate(
        workspace_id=ws_id,
        source_id=src.id,
        trigger="test",
        source_repo=container.sources,
        run_repo=container.runs,
        snapshot_repo=container.snapshots,
        diff_repo=container.diffs,
        registry=container.registry,
    )
    assert snap is not None
    rm_ver = container.ref_models.save_version(
        build_model_version(ws_id, load_reference_model_file(EDUCATION_MODEL_YAML))
    )
    full_snap = container.snapshots.get(ws_id, snap.id, include_objects=True)
    assert full_snap is not None
    cands = match_snapshot(full_snap, rm_ver)
    container.ref_models.save_candidates(cands)
    for c in cands:
        if c.column_name == "grade" and c.status == MappingStatus.NEEDS_REVIEW:
            apply_review_decision(
                repo=container.ref_models,
                workspace_id=ws_id,
                candidate_id=c.id,
                reviewer="qa",
                action=ReviewAction.APPROVE,
                rationale="Approved for test",
            )
    return src.id


def test_sql_guard_blocks_unsafe_and_hallucinated_sql(school_sqlite_db: Path, tmp_path: Path) -> None:
    cfg = Settings(
        storage_mode="separate",
        allow_legacy_separate=True,
        metadata_db_url=f"sqlite:///{(tmp_path / 'guard_meta.db').as_posix()}",
        default_workspace_id="ws_guard",
        default_workspace_name="Guard",
        ai_env_path=None,
        ai_config_path=None,
    )
    container = build_container(cfg)
    src_id = _seed_test_school_source(container, "ws_guard", school_sqlite_db)
    src = container.sources.get("ws_guard", src_id)
    assert src is not None and src.active_snapshot_id is not None
    snap = container.snapshots.get("ws_guard", src.active_snapshot_id, include_objects=True)
    assert snap is not None

    # Dangerous / non-SELECT queries must be blocked
    for bad in [
        "DROP TABLE students",
        "DELETE FROM students WHERE student_id = 1",
        "INSERT INTO students (student_id, full_name, grade, class) VALUES (9, 'X', 10, 'A')",
        "SELECT * FROM students; DROP TABLE students",
        "SELECT load_file('/etc/passwd') FROM students",
        "SELECT * FROM nonexistent_table",
        "SELECT s.ghost_col FROM students s",
        "SELECT ghost_col FROM students",
        "SELECT full_name, fake_col FROM students",
    ]:
        res = validate_read_only_sql(bad, snap, dialect="sqlite", max_rows=50)
        assert not res.valid, f"Expected SQL to be blocked: {bad}"

    # Unqualified valid query preserves SQL without injecting LIMIT; aliases in ORDER BY work
    ok_no_lim = validate_read_only_sql(
        "SELECT grade, COUNT(*) AS cnt FROM students GROUP BY grade ORDER BY cnt",
        snap,
        dialect="sqlite",
        max_rows=50,
    )
    assert ok_no_lim.valid
    assert ok_no_lim.limit_applied is None
    assert "LIMIT" not in ok_no_lim.normalized_sql.upper()

    # Explicit LIMIT above max_rows is still capped
    ok = validate_read_only_sql("SELECT s.grade FROM students s LIMIT 9999", snap, dialect="sqlite", max_rows=50)
    assert ok.valid
    assert ok.limit_applied == 50
    assert "LIMIT 50" in ok.normalized_sql.upper()
    container.db.dispose()


def test_hot_swap_ai_never_leaks_raw_api_key() -> None:
    mgr = HotSwapAIManager(DefaultSecretResolver())
    assert mgr.config.provider == "builtin"

    raw_secret = "-".join(("sk", "super", "secret", "value", "9876"))  # synthetic test token
    state = mgr.update(
        provider="openai",
        model="gpt-4o-mini",
        runtime_api_key=raw_secret,
    )
    assert state["config"]["provider"] == "openai"
    assert state["has_api_key"] is True
    assert raw_secret not in str(state)
    assert state["key_preview"] == "***9876"

    cleared = mgr.update(provider="openai", clear_runtime_key=True)
    assert cleared["using_runtime_key"] is False

    gemini = mgr.update(provider="gemini")
    assert gemini["config"]["provider"] == "gemini"
    assert "generativelanguage" in gemini["config"]["base_url"]

    listed = mgr.list_models(provider="gemini")
    assert listed["source"] == "preset"
    assert "gemini-3.5-flash-lite" in listed["models"]
    assert "gemini-flash-latest" in listed["models"]


def test_chat_acceptance_demo_and_ambiguity(school_sqlite_db: Path, tmp_path: Path) -> None:
    cfg = Settings(
        storage_mode="separate",
        allow_legacy_separate=True,
        metadata_db_url=f"sqlite:///{(tmp_path / 'chat_meta.db').as_posix()}",
        default_workspace_id="ws_chat",
        default_workspace_name="Chat Demo",
        ai_env_path=None,
        ai_config_path=None,
    )
    container = build_container(cfg)
    src_id = _seed_test_school_source(container, "ws_chat", school_sqlite_db)
    app = create_app(cfg, container=container)
    client = TestClient(app)

    # 1. Bare ambiguous term triggers clarifying question instead of guessing
    amb = client.post(f"/api/v1/sources/{src_id}/ask", json={"question": "Show students by grade"})
    assert amb.status_code == 200
    assert amb.json()["clarifying_question"] is not None
    assert len(amb.json()["clarifying_options"]) >= 2

    # 2. Disambiguated Section 7 acceptance question joins students.grade & exam_results.grade
    ans = client.post(
        f"/api/v1/sources/{src_id}/ask",
        json={"question": "Show student count by academic standard and examination result grade"},
    )
    assert ans.status_code == 200
    body = ans.json()
    assert body["error"] is None
    assert body["validation"]["valid"] is True
    assert "s.grade" in body["sql"]
    assert "e.grade" in body["sql"]
    assert "JOIN exam_results" in body["sql"].upper() or "JOIN EXAM_RESULTS" in body["sql"].upper()
    assert body["row_count"] == 3

    # 3. Hot-swap API endpoints work cleanly
    sw = client.put("/api/v1/ai/config", json={"provider": "groq", "model": "openai/gpt-oss-120b"})
    assert sw.status_code == 200
    assert sw.json()["config"]["provider"] == "groq"
    container.db.dispose()


def test_env_persistence_multi_api_and_auto_failover(tmp_path: Path, monkeypatch) -> None:
    import os

    env_file = tmp_path / ".env"
    cfg_file = tmp_path / "ai_providers.json"
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    fake_gem = "AIza" + "GemKey1111"
    fake_groq = "gsk" + "GroqKey2222"
    mgr1 = HotSwapAIManager(DefaultSecretResolver(), env_path=env_file, config_path=cfg_file)
    mgr1.update(provider="gemini", model="gemini-3.5-flash-lite", runtime_api_key=fake_gem)
    mgr1.update(provider="groq", model="openai/gpt-oss-120b", runtime_api_key=fake_groq, activate=False)

    # Verify keys are persisted in .env (NOT in ai_providers.json)
    env_text = env_file.read_text(encoding="utf-8")
    assert f"GEMINI_API_KEY={fake_gem}" in env_text
    assert f"GROQ_API_KEY={fake_groq}" in env_text
    cfg_text = cfg_file.read_text(encoding="utf-8")
    assert fake_gem not in cfg_text
    assert fake_groq not in cfg_text

    # Simulate server restart: fresh manager restores both providers and active pointer
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    mgr2 = HotSwapAIManager(DefaultSecretResolver(), env_path=env_file, config_path=cfg_file)
    state = mgr2.public_state()
    assert state["config"]["provider"] == "gemini"
    assert len(state["connections"]) == 2
    assert os.environ["GEMINI_API_KEY"] == fake_gem
    assert os.environ["GROQ_API_KEY"] == fake_groq

    # Reorder priority & simulate 429 rate-limit failover gemini -> groq
    class _LimitLLM:
        def complete(self, prompt: str, *, system: str = "") -> str:
            raise RuntimeError("HTTP 429 rate limit exceeded: quota exhausted")

    class _OkLLM:
        def complete(self, prompt: str, *, system: str = "") -> str:
            return '{"normalized_question": "How many rows?", "sql": "SELECT 1"}'

    monkeypatch.setattr(
        mgr2,
        "_build_client_for",
        lambda c: _LimitLLM() if c.provider == "gemini" else _OkLLM(),
    )
    reply, used_prov, used_model, events = mgr2.complete_with_failover("how many rows")
    assert used_prov == "groq"
    assert used_model == "openai/gpt-oss-120b"
    assert "SELECT 1" in reply
    assert len(events) == 1
    assert "Auto-failover" in events[0]
    assert mgr2.config.provider == "groq"

    # Removing a provider with remove_key=True removes it from .env too
    mgr2.remove_connection("gemini", remove_key=True)
    assert "GEMINI_API_KEY" not in env_file.read_text(encoding="utf-8")
    assert f"GROQ_API_KEY={fake_groq}" in env_file.read_text(encoding="utf-8")


def test_freellmapi_preset_detection_and_auto_model() -> None:
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rad_sdb.agent.providers import PRESET_MAP, detect_freellmapi_server

    preset = PRESET_MAP["freellmapi"]
    assert preset.default_base_url == "http://127.0.0.1:31415/v1"
    assert preset.default_env_var == "FREELLMAPI_API_KEY"
    assert preset.default_model == "auto"

    test_key = "-".join(("freellmapi", "test", "key"))

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            auth = self.headers.get("Authorization", "")
            if auth == f"Bearer {test_key}":
                body = json.dumps({"data": [{"id": "groq/llama-3.3-70b"}, {"id": "google/gemini-2.5-flash"}]}).encode()
                self.send_response(200)
            else:
                body = json.dumps({"error": {"message": "Invalid API key", "type": "authentication_error"}}).encode()
                self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}/v1"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        st = detect_freellmapi_server(candidates=((port, base),), use_cache=False)
        assert st["running"] is True
        assert st["port"] == port
        assert st["base_url"] == base

        mgr = HotSwapAIManager(DefaultSecretResolver())
        models = mgr.list_models(
            provider="freellmapi",
            base_url=base,
            runtime_api_key=test_key,
        )
        assert models["source"] == "live"
        assert models["models"][0] == "auto"
        assert "groq/llama-3.3-70b" in models["models"]
    finally:
        srv.shutdown()
        srv.server_close()
