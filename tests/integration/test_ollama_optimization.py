"""Phase 3 tests for the opt-in native Ollama ``/api/chat`` optimization path.

Tests all required behaviors deterministically via a local mock Ollama server
returning native ``load_duration``, ``prompt_eval_duration``, ``eval_duration``,
and ``total_duration`` fields. Live Ollama hardware benchmarks are marked separately
when Ollama is not installed locally.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from rad_sdb.agent.formatter import format_structured_result, should_use_ai_summary
from rad_sdb.agent.memory import ConnectionMemoryStore, ConversationTurn
from rad_sdb.agent.ollama_runtime import (
    HostHardware,
    InstalledOllamaModel,
    compute_execution_profile,
    select_best_model,
)
from rad_sdb.agent.planner import OLLAMA_SQL_JSON_SCHEMA, plan_question
from rad_sdb.agent.providers import HotSwapAIManager, OllamaNativeLLM, OllamaSettings
from rad_sdb.apps.api.main import create_app
from rad_sdb.core.config import Settings
from rad_sdb.core.secrets import DefaultSecretResolver
from rad_sdb.intelligence.context_builder import SnapshotContextCache, build_context_packet
from rad_sdb.metadata.models import (
    CatalogSnapshot,
    ColumnDef,
    ConstraintDef,
    ConstraintType,
    ObjectType,
    SchemaObject,
    SnapshotStatus,
)


class _MockOllamaServer:
    """Thread-safe local HTTP mock implementing Ollama ``/api/chat`` and ``/v1/chat/completions``."""

    def __init__(self, handler_fn: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._handler_fn = handler_fn
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                body = json.loads(raw)
                parent.calls.append({"path": self.path, "body": body})
                status, resp = parent._handler_fn(self.path, body, len(parent.calls))
                payload = json.dumps(resp).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._srv.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def _ollama_chat_resp(content: str, *, load_ns: int = 12_000_000) -> dict[str, Any]:
    return {
        "model": "test-model",
        "message": {"role": "assistant", "content": content},
        "done": True,
        "load_duration": load_ns,
        "prompt_eval_duration": 35_000_000,
        "eval_duration": 80_000_000,
        "total_duration": load_ns + 115_000_000,
        "prompt_eval_count": 120,
        "eval_count": 32,
    }


def _make_school_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE students (id INTEGER PRIMARY KEY, name TEXT, score INTEGER, grp TEXT)")
        conn.execute("CREATE TABLE courses (id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute(
            "CREATE TABLE enrollments ("
            "id INTEGER PRIMARY KEY, "
            "student_id INTEGER REFERENCES students(id), "
            "course_id INTEGER REFERENCES courses(id))"
        )
        conn.executemany(
            "INSERT INTO students (id, name, score, grp) VALUES (?, ?, ?, ?)",
            [
                (1, "Asha", 92, "A"),
                (2, "Ravi", 78, "B"),
                (3, "Meera", 88, "A"),
                (4, "Dev", 70, "B"),
                (5, "Kiran", 95, "A"),
            ],
        )
        conn.executemany("INSERT INTO courses (id, title) VALUES (?, ?)", [(1, "Math"), (2, "Physics")])
        conn.executemany(
            "INSERT INTO enrollments (id, student_id, course_id) VALUES (?, ?, ?)",
            [(1, 1, 1), (2, 1, 2), (3, 2, 1), (4, 3, 2), (5, 5, 1)],
        )
        conn.commit()
    finally:
        conn.close()


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "storage_mode": "in_db",
        "connections_registry_path": str(tmp_path / "connections.json"),
        "ai_env_path": None,
        "ai_config_path": None,
        "default_workspace_id": "ws_ollama",
        "ollama_optimize_enabled": True,
        "ollama_adaptive_hardware": False,
        "ollama_keep_alive": "30m",
        "ollama_num_ctx": 4096,
        "ollama_num_predict_sql": 160,
        "ollama_num_predict_summary": 160,
        "ollama_max_context_tables": 5,
        "ollama_max_context_chars": 2200,
        "ollama_disable_thinking": True,
        "ollama_max_sql_retries": 1,
        "ollama_history_turns": 3,
    }
    data.update(overrides)
    return Settings(**data)


def test_ollama_simple_count_uses_one_call_and_complex_uses_two(tmp_path: Path) -> None:
    db_path = tmp_path / "school.db"
    _make_school_db(db_path)

    def handler(path: str, body: dict[str, Any], idx: int) -> tuple[int, dict[str, Any]]:
        assert path == "/api/chat"
        user_msg = body["messages"][-1]["content"]
        last_line = user_msg.splitlines()[-1].lower()
        if "Result JSON:" in user_msg:
            return 200, _ollama_chat_resp("Group A averages 91.67 vs Group B at 74.00.")
        if last_line.endswith("question: hello"):
            return 200, _ollama_chat_resp(
                json.dumps(
                    {
                        "intent": "chat",
                        "normalized_question": "Hello",
                        "sql": "",
                        "reply": "Hello! Ask me anything about your database tables or data.",
                        "needs_clarification": False,
                        "clarification_question": "",
                    }
                )
            )
        if "how many" in last_line:
            return 200, _ollama_chat_resp(
                json.dumps(
                    {
                        "normalized_question": "How many students are enrolled?",
                        "sql": "SELECT COUNT(*) AS student_count FROM students",
                        "needs_clarification": False,
                        "clarification_question": "",
                    }
                )
            )
        return 200, _ollama_chat_resp(
            json.dumps(
                {
                    "normalized_question": "Compare and explain average score by group",
                    "sql": "SELECT grp, AVG(score) AS avg_score FROM students GROUP BY grp ORDER BY grp",
                    "needs_clarification": False,
                    "clarification_question": "",
                }
            )
        )

    mock = _MockOllamaServer(handler)
    try:
        app = create_app(_make_settings(tmp_path))
        with TestClient(app) as client:
            client.put(
                "/api/v1/ai/config",
                json={
                    "provider": "ollama",
                    "model": "custom-local-model",
                    "base_url": f"{mock.base_url}/v1",
                },
            )
            src_id = client.post(
                "/api/v1/sources",
                json={"name": "s1", "provider": "sqlite", "database_name": str(db_path), "secret_ref_uri": "none://"},
            ).json()["id"]
            client.post(f"/api/v1/sources/{src_id}/scans", json={"trigger": "manual"})

            # 0. Simple typo single-table count ("how many studnts") -> dynamically planned by Ollama (1 call, no templates!)
            r0 = client.post(
                f"/api/v1/sources/{src_id}/ask",
                json={"question": "how many studnts", "ai_summarize": True, "session_id": "t1"},
            ).json()
            assert r0["error"] is None
            assert r0["llm_calls"] == 1
            assert r0["memory_turns_used"] == 0
            assert r0["row_count"] == 1
            assert r0["rows"][0]["student_count"] == 5
            assert len(mock.calls) == 1

            # 1. Filtered COUNT with ai_summarize=True -> EXACTLY 1 Ollama call!
            r1 = client.post(
                f"/api/v1/sources/{src_id}/ask",
                json={"question": "how many students have score above 80", "ai_summarize": True, "session_id": "t1"},
            ).json()
            assert r1["error"] is None
            assert r1["llm_calls"] == 1
            assert r1["retry_count"] == 0
            assert r1["memory_turns_used"] == 0
            assert r1["row_count"] == 1
            assert r1["summary_source"] == "code"
            assert r1["ollama_load_duration_ms"] == 12.0
            assert r1["ollama_prompt_eval_duration_ms"] == 35.0
            assert r1["ollama_eval_duration_ms"] == 80.0
            assert r1["ollama_total_duration_ms"] == 127.0
            assert len(mock.calls) == 2

            # Verify native /api/chat payload parameters
            req1 = mock.calls[1]["body"]
            assert req1["keep_alive"] == "30m"
            assert req1["stream"] is False
            assert req1["think"] is False
            assert req1["format"] == OLLAMA_SQL_JSON_SCHEMA
            assert req1["options"]["temperature"] == 0.0
            assert req1["options"]["num_ctx"] == 4096
            assert req1["options"]["num_predict"] == 160
            # Question must be at the END of the user message for KV prompt-cache reuse
            assert req1["messages"][-1]["content"].rstrip().endswith("Question: how many students have score above 80")
            assert "History:" not in req1["messages"][-1]["content"]
            assert "SQL:" not in req1["messages"][-1]["content"]

            # 2. Complex compare & explain query -> EXACTLY 2 Ollama calls!
            r2 = client.post(
                f"/api/v1/sources/{src_id}/ask",
                json={"question": "compare and explain average score by group", "ai_summarize": True, "session_id": "t1"},
            ).json()
            assert r2["error"] is None
            assert r2["llm_calls"] == 2
            assert r2["retry_count"] == 0
            assert r2["memory_turns_used"] == 0
            assert r2["summary_source"] == "ai"
            assert "Group A" in r2["response_summary"]
            assert len(mock.calls) == 4  # 1 from r0 + 1 from r1 + 2 from r2
            assert mock.calls[3]["body"]["options"]["num_predict"] == 160
            assert mock.calls[3]["body"]["options"]["num_ctx"] == 4096
            assert "untrusted data" in mock.calls[3]["body"]["messages"][0]["content"].lower()
            # Every Ollama question is processed independently — NO prior history or SQL leaked
            follow_prompt = mock.calls[2]["body"]["messages"][-1]["content"]
            assert "History:" not in follow_prompt
            assert "SQL:" not in follow_prompt
            assert "Summary:" not in follow_prompt

            # 3. Greeting ("hello") is classified dynamically as intent=chat with NO SQL executed
            r_hi = client.post(
                f"/api/v1/sources/{src_id}/ask",
                json={"question": "hello", "ai_summarize": True, "session_id": "t1"},
            ).json()
            assert r_hi["error"] is None
            assert r_hi["intent"] == "chat"
            assert r_hi["sql"] == ""
            assert r_hi["llm_calls"] == 1
            assert r_hi["memory_turns_used"] == 0
            assert "hello" in r_hi["response_summary"].lower()
    finally:
        mock.close()


def test_ollama_http_reuse_think_fallback_and_errors() -> None:
    seen_think: list[bool] = []

    def handler(path: str, body: dict[str, Any], idx: int) -> tuple[int, dict[str, Any]]:
        has_think = "think" in body
        seen_think.append(has_think)
        if has_think:
            return 400, {"error": "unknown field 'think'"}
        return 200, _ollama_chat_resp('{"normalized_question":"ok","sql":"SELECT 1","needs_clarification":false,"clarification_question":""}')

    mock = _MockOllamaServer(handler)
    try:
        llm = OllamaNativeLLM(
            base_url=f"{mock.base_url}/v1",
            model="legacy-local",
            settings=OllamaSettings(disable_thinking=True, num_ctx=4096),
        )
        c1 = llm._get_http_client()
        _txt, m1 = llm.chat("Question: test 1", system="sys")
        assert m1.thinking_fallback_used is True
        c2 = llm._get_http_client()
        assert c1 is c2  # Reused single HTTP client!
        _txt2, m2 = llm.chat("Question: test 2", system="sys")
        assert m2.thinking_fallback_used is False
        assert seen_think == [True, False, False]  # Remembered unsupported `think`!

        # Oversized prompt caught before silent truncation
        try:
            llm.chat("x" * 20000, system="sys")
            raise AssertionError("Expected oversized prompt error")
        except RuntimeError as exc:
            assert "too large" in str(exc).lower()
            assert "UDB_OLLAMA_NUM_CTX" in str(exc)
        llm.close()
    finally:
        mock.close()

    # 404 model not found
    mock404 = _MockOllamaServer(lambda *_: (404, {"error": "model not found"}))
    try:
        llm404 = OllamaNativeLLM(base_url=mock404.base_url, model="missing-model")
        try:
            llm404.chat("hi")
            raise AssertionError("Expected 404 error")
        except RuntimeError as exc:
            assert "not found" in str(exc).lower()
            assert "ollama pull" in str(exc).lower()
        llm404.close()
    finally:
        mock404.close()

    # Server unavailable
    llm_down = OllamaNativeLLM(base_url="http://127.0.0.1:1", model="local")
    try:
        llm_down.chat("hi")
        raise AssertionError("Expected unavailable error")
    except RuntimeError as exc:
        assert "unavailable" in str(exc).lower()
    finally:
        llm_down.close()

    # Invalid JSON from model does not leak to SQLGlot
    snap = CatalogSnapshot(
        id="snap_x", workspace_id="w", source_id="s", scan_run_id="r", version_number=1,
        status=SnapshotStatus.ACTIVE, content_hash="h", object_count=1, column_count=1,
        objects=(SchemaObject(id="o1", schema_name="main", name="items", object_type=ObjectType.TABLE, content_hash="h1", columns=(ColumnDef(id="c1", name="id", data_type="INT", normalized_type="integer", ordinal_position=1, is_primary_key=True),)),),
    )
    mock_bad = _MockOllamaServer(lambda *_: (200, _ollama_chat_resp("not valid json {{{")))
    try:
        mgr = HotSwapAIManager(DefaultSecretResolver(), ollama_settings=OllamaSettings())
        mgr.update(provider="ollama", model="m", base_url=mock_bad.base_url)
        ctx = build_context_packet(snap, [], question="items")
        ans = plan_question(question="show items where id > 0", snapshot=snap, context=ctx, ai_manager=mgr)
        assert ans.error is not None and "invalid or empty json" in ans.error.lower()
        assert ans.validation is None
        mgr.close()
    finally:
        mock_bad.close()


def test_ollama_retry_only_syntax_never_security(tmp_path: Path) -> None:
    snap = CatalogSnapshot(
        id="snap_sec",
        workspace_id="w",
        source_id="s",
        scan_run_id="r",
        version_number=1,
        status=SnapshotStatus.ACTIVE,
        content_hash="h",
        object_count=1,
        column_count=2,
        objects=(
            SchemaObject(
                id="o1",
                schema_name="main",
                name="students",
                object_type=ObjectType.TABLE,
                content_hash="h1",
                columns=(
                    ColumnDef(id="c1", name="id", data_type="INT", normalized_type="integer", ordinal_position=1, is_primary_key=True),
                    ColumnDef(id="c2", name="full_name", data_type="TEXT", normalized_type="text", ordinal_position=2),
                ),
            ),
        ),
    )
    ctx = build_context_packet(snap, [], question="students")

    # 1. Unknown column triggers EXACTLY 1 correction retry and succeeds
    mock_fix = _MockOllamaServer(
        lambda _p, _b, i: (
            200,
            _ollama_chat_resp(
                json.dumps(
                    {
                        "normalized_question": "List student names",
                        "sql": "SELECT s.wrong_col FROM students s" if i == 1 else "SELECT s.full_name FROM students s",
                        "needs_clarification": False,
                        "clarification_question": "",
                    }
                )
            ),
        )
    )
    try:
        mgr = HotSwapAIManager(DefaultSecretResolver(), ollama_settings=OllamaSettings(max_sql_retries=1))
        mgr.update(provider="ollama", model="m", base_url=mock_fix.base_url)
        ans = plan_question(question="list student names", snapshot=snap, context=ctx, ai_manager=mgr)
        assert ans.error is None
        assert ans.retry_count == 1
        assert ans.llm_calls == 2
        assert "full_name" in ans.sql
        mgr.close()
    finally:
        mock_fix.close()

    # 2. Security rejections (DROP, multi-statement, _udb_*) MUST NEVER RETRY
    for unsafe_sql in (
        "DROP TABLE students",
        "SELECT 1; DROP TABLE students",
        "SELECT * FROM _udb_data_sources",
    ):
        mock_sec = _MockOllamaServer(
            lambda _p, _b, _i, q=unsafe_sql: (
                200,
                _ollama_chat_resp(
                    json.dumps(
                        {
                            "normalized_question": "bad",
                            "sql": q,
                            "needs_clarification": False,
                            "clarification_question": "",
                        }
                    )
                ),
            )
        )
        try:
            mgr = HotSwapAIManager(DefaultSecretResolver(), ollama_settings=OllamaSettings(max_sql_retries=1))
            mgr.update(provider="ollama", model="m", base_url=mock_sec.base_url)
            ans = plan_question(question="show students ordered by name", snapshot=snap, context=ctx, ai_manager=mgr)
            assert ans.error is not None
            assert ans.retry_count == 0
            assert ans.llm_calls == 1
            assert len(mock_sec.calls) == 1
            mgr.close()
        finally:
            mock_sec.close()


def test_bridge_table_cache_truncation_null_and_flag_toggle(tmp_path: Path) -> None:
    # 1. Bridge table discovery (students <-> enrollments <-> courses)
    snap = CatalogSnapshot(
        id="snap_b1",
        workspace_id="w",
        source_id="src_a",
        scan_run_id="r",
        version_number=1,
        status=SnapshotStatus.ACTIVE,
        content_hash="h",
        object_count=3,
        column_count=6,
        objects=(
            SchemaObject(id="s", schema_name="main", name="students", object_type=ObjectType.TABLE, content_hash="1", columns=(ColumnDef(id="cs1", name="id", data_type="INT", normalized_type="integer", ordinal_position=1, is_primary_key=True),)),
            SchemaObject(id="c", schema_name="main", name="courses", object_type=ObjectType.TABLE, content_hash="2", columns=(ColumnDef(id="cc1", name="id", data_type="INT", normalized_type="integer", ordinal_position=1, is_primary_key=True),)),
            SchemaObject(
                id="e",
                schema_name="main",
                name="enrollments",
                object_type=ObjectType.TABLE,
                content_hash="3",
                columns=(
                    ColumnDef(id="ce1", name="student_id", data_type="INT", normalized_type="integer", ordinal_position=1),
                    ColumnDef(id="ce2", name="course_id", data_type="INT", normalized_type="integer", ordinal_position=2),
                ),
                constraints=(
                    ConstraintDef(id="fk1", constraint_type=ConstraintType.FOREIGN_KEY, columns=("student_id",), referred_schema="main", referred_table="students", referred_columns=("id",)),
                    ConstraintDef(id="fk2", constraint_type=ConstraintType.FOREIGN_KEY, columns=("course_id",), referred_schema="main", referred_table="courses", referred_columns=("id",)),
                ),
            ),
        ),
    )
    pkt = build_context_packet(
        snap, [], ranked_table_names=["students", "courses"], max_tables=5, include_bridge_tables=True
    )
    assert {t.qualified_name for t in pkt.tables} == {"main.students", "main.courses", "main.enrollments"}

    # 2. Per-DB isolated cache invalidates on snapshot change
    cache = SnapshotContextCache()
    cache.put("src_a", "snap_b1", "k", pkt)
    assert cache.get("src_a", "snap_b1", "k") is pkt
    assert cache.get("src_b", "snap_b1", "k") is None
    assert cache.get("src_a", "snap_b2", "k") is None

    # 3. Empty, NULL aggregate, and truncated summaries skip extra LLM call
    st_empty, _ = format_structured_result("find x", ["id"], [])
    assert should_use_ai_summary("explain x", st_empty, row_count=0) == (False, "empty_result_template")
    st_null, s_null = format_structured_result("avg score", ["AVG(score)"], [{"AVG(score)": None}])
    assert "NULL" in s_null
    assert should_use_ai_summary("explain avg", st_null, row_count=1) == (False, "null_aggregate_template")
    st_tr, s_tr = format_structured_result(
        "list sales", ["name", "amt"], [{"name": "A", "amt": 10}, {"name": "B", "amt": 20}], truncated=True, max_rows_limit=2
    )
    assert st_tr["truncated"] is True
    assert "truncated" in s_tr.lower()
    assert "not full totals" in s_tr.lower()
    assert should_use_ai_summary("list sales", st_tr, row_count=2, truncated=True) == (False, "plain_table_template")
    assert should_use_ai_summary("compare and explain sales", st_tr, row_count=2, truncated=True)[0] is True

    # 4. Flag OFF (ollama_optimize_enabled=False) & Gemini regression -> uses OpenAICompatibleLLM (/v1/chat/completions)
    mock_v1 = _MockOllamaServer(
        lambda path, _b, _i: (
            200,
            {"choices": [{"message": {"content": '{"intent":"data_query","normalized_question":"ok","sql":"SELECT 1","reply":""}'}}]},
        )
    )
    try:
        mgr_off = HotSwapAIManager(
            DefaultSecretResolver(),
            ollama_settings=OllamaSettings(optimize_enabled=False),
        )
        mgr_off.update(provider="ollama", model="m", base_url=f"{mock_v1.base_url}/v1")
        assert mgr_off.is_ollama_optimized() is False
        mgr_off.complete_with_failover("hi")
        assert mock_v1.calls[-1]["path"] == "/v1/chat/completions"

        # Switching to Gemini uses /v1/chat/completions completely unchanged
        mgr_off.update(provider="gemini", model="gemini-3.5-flash-lite", base_url=f"{mock_v1.base_url}/v1", runtime_api_key="test-key")
        assert mgr_off.is_ollama_optimized() is False
        mgr_off.complete_with_failover("hi")
        assert mock_v1.calls[-1]["path"] == "/v1/chat/completions"
    finally:
        mock_v1.close()

    # 5. Memory format without summary for Ollama follow-ups
    mem = ConnectionMemoryStore()
    mem.record_turn(
        workspace_id="w",
        source_id="src_a",
        session_id="s1",
        turn=ConversationTurn(question="q1", sql="SELECT * FROM students", summary="Big summary text", snapshot_id="snap_b1"),
    )
    compact = mem.format_for_prompt("w", "src_a", "s1", include_summary=False)
    assert "SELECT * FROM students" in compact
    assert "Big summary text" not in compact
    assert httpx.Client is not None


def test_ollama_adaptive_hardware_profiles_and_model_selection() -> None:
    installed = [
        InstalledOllamaModel(name="alpha:1.5b", size_bytes=1_000_000_000, parameter_billions=1.5, family="alpha", quantization="Q4_0"),
        InstalledOllamaModel(name="beta:4b", size_bytes=2_600_000_000, parameter_billions=4.0, family="beta", quantization="Q4_K_M"),
        InstalledOllamaModel(name="beta-coder:7b", size_bytes=4_500_000_000, parameter_billions=7.0, family="beta", quantization="Q4_K_M"),
        InstalledOllamaModel(name="gamma:14b", size_bytes=9_000_000_000, parameter_billions=14.0, family="gamma", quantization="Q4_K_M"),
    ]

    # 1. Tier computation across GPU/CPU and OS profiles
    cases = [
        ("high_gpu", HostHardware("Linux", "x86_64", 16, 64.0, 48.0, 12.0, True), 8192, None),
        ("mid_gpu", HostHardware("Windows", "AMD64", 12, 32.0, 20.0, 6.0, True), 6144, None),
        ("high_cpu", HostHardware("Darwin", "arm64", 8, 16.0, 10.0, 0.0, False), 4096, 7),
        ("mid_cpu", HostHardware("Linux", "x86_64", 4, 8.0, 5.0, 0.0, False), 2048, 3),
        ("low_cpu", HostHardware("Windows", "AMD64", 2, 4.0, 2.0, 0.0, False), 2048, 1),
    ]
    for expected_tier, hw, expected_ctx, expected_threads in cases:
        prof = compute_execution_profile(
            "http://127.0.0.1:11434",
            installed_models=installed,
            hardware=hw,
        )
        assert prof.tier == expected_tier
        assert prof.num_ctx == expected_ctx
        assert prof.num_thread == expected_threads
        assert prof.model_auto_selected is True
        assert prof.selected_model in {m.name for m in installed}

    # 2. Model selection logic (zero hardcoded names)
    low_hw = HostHardware("Windows", "AMD64", 2, 4.0, 2.0, 0.0, False)
    assert select_best_model(installed, low_hw) == ("alpha:1.5b", True)

    high_gpu_hw = HostHardware("Linux", "x86_64", 16, 64.0, 48.0, 12.0, True)
    assert select_best_model(installed, high_gpu_hw) == ("beta-coder:7b", True)

    # Respects explicit installed model
    assert select_best_model(installed, low_hw, requested_model="beta:4b") == ("beta:4b", False)
    # Falls back to best fitting installed model when requested model is absent
    assert select_best_model(installed, low_hw, requested_model="missing:99b") == ("alpha:1.5b", True)
    # Empty install list returns requested model untouched
    assert select_best_model([], high_gpu_hw, requested_model="custom:3b") == ("custom:3b", False)
    assert select_best_model([], high_gpu_hw) == ("", False)

    # 3. OllamaNativeLLM passes num_thread on CPU and omits it on GPU
    mock = _MockOllamaServer(lambda *_: (200, _ollama_chat_resp('{"ok":true}')))
    try:
        cpu_llm = OllamaNativeLLM(
            base_url=mock.base_url,
            model="beta:4b",
            settings=OllamaSettings(disable_thinking=False, num_ctx=2048),
            num_thread=3,
        )
        cpu_llm.chat("hi")
        assert mock.calls[-1]["body"]["options"]["num_thread"] == 3
        cpu_llm.close()

        gpu_llm = OllamaNativeLLM(
            base_url=mock.base_url,
            model="beta:4b",
            settings=OllamaSettings(disable_thinking=False, num_ctx=8192),
            num_thread=None,
        )
        gpu_llm.chat("hi")
        assert "num_thread" not in mock.calls[-1]["body"]["options"]
        gpu_llm.close()
    finally:
        mock.close()

    # 4. public_state exposes ollama_profile only when active provider is Ollama
    mgr = HotSwapAIManager(
        DefaultSecretResolver(),
        ollama_settings=OllamaSettings(optimize_enabled=True, adaptive_hardware=True),
    )
    mgr.update(provider="ollama", model="beta:4b", base_url="http://127.0.0.1:1")
    state_ol = mgr.public_state()
    assert state_ol["ollama_profile"] is not None
    assert "tier" in state_ol["ollama_profile"]
    assert "os" in state_ol["ollama_profile"]
    mgr.update(provider="gemini", model="gemini-3.5-flash-lite", runtime_api_key="test-key")
    assert mgr.public_state()["ollama_profile"] is None
    mgr.close()
