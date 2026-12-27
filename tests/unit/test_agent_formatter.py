"""Unit tests for dynamic structured result formatting and question normalization."""

from __future__ import annotations

from rad_sdb.agent.formatter import format_structured_result
from rad_sdb.agent.planner import (
    _extract_normalized_and_sql,
    _extract_plan_payload,
    _quick_conversational_reply,
    _quick_schema_reply,
)
from rad_sdb.metadata.models import CatalogSnapshot, ObjectType, SchemaObject, SnapshotStatus


def test_conversational_greeting_and_intent_routing() -> None:
    snap = CatalogSnapshot(
        id="snap_hi",
        workspace_id="ws_1",
        source_id="src_1",
        scan_run_id="run_1",
        version_number=1,
        status=SnapshotStatus.ACTIVE,
        content_hash="abc",
        object_count=1,
        column_count=0,
        objects=(
            SchemaObject(
                id="o1",
                snapshot_id="snap_hi",
                schema_name="school_db",
                name="students",
                object_type=ObjectType.TABLE,
                content_hash="h1",
                columns=(),
            ),
        ),
    )
    quick = _quick_conversational_reply("hello", snap, "school_db", "mysql")
    assert quick is not None
    text, intent = quick
    assert intent == "chat"
    assert "school_db" in text and "students" in text

    intent2, _norm2, sql2, reply2 = _extract_plan_payload(
        '{"intent": "general", "normalized_question": "What is a foreign key?", "sql": "", "reply": "A foreign key links a column in one table to a primary key in another."}',
        "what is a foreign key",
    )
    assert intent2 == "general"
    assert sql2 == ""
    assert "foreign key" in reply2.lower()

    # Regression: extra trailing brace `}}` in LLM JSON must NEVER fall through to SQLGlot
    bad_json = (
        '{"intent": "schema_info", "normalized_question": "How many tables are in the erp_db database?", '
        '"sql": "", "reply": "There are 528 base tables and 5 views."}}'
    )
    intent3, norm3, sql3, reply3 = _extract_plan_payload(bad_json, "how many tables")
    assert intent3 == "schema_info"
    assert sql3 == ""
    assert "528" in reply3
    assert "erp_db" in norm3

    # Exact zero-token schema metadata reply
    schema_ans = _quick_schema_reply("how many tables", snap, "school_db", "mysql")
    assert schema_ans is not None
    s_text, s_intent = schema_ans
    assert s_intent == "schema_info"
    assert "**1** base table(s)" in s_text
    assert "school_db" in s_text


def test_extract_normalized_and_sql_json_and_fallback() -> None:
    raw_json = '```json\n{"normalized_question": "How many students are enrolled?", "sql": "SELECT COUNT(*) AS student_count FROM students"}\n```'
    norm, sql = _extract_normalized_and_sql(raw_json, "how many students")
    assert norm == "How many students are enrolled?"
    assert sql == "SELECT COUNT(*) AS student_count FROM students"

    # Fallback when model ignores JSON and returns plain fenced SQL
    raw_sql = "```sql\nSELECT COUNT(*) FROM students;\n```"
    norm2, sql2 = _extract_normalized_and_sql(raw_sql, "how many students")
    assert norm2 == "How many students?"
    assert sql2 == "SELECT COUNT(*) FROM students"


def test_format_structured_result_all_shapes() -> None:
    # 1. Scalar metric (1x1)
    st1, sum1 = format_structured_result("How many students?", ["COUNT(*)"], [{"COUNT(*)": 100}])
    assert st1["kind"] == "metric"
    assert st1["value"] == 100
    assert st1["label"] == "Total Students"
    assert "100" in sum1

    # 2. Single record detail (1xN)
    st2, sum2 = format_structured_result(
        "Find employee details",
        ["id", "emp_code", "city"],
        [{"id": 1, "emp_code": "HREM-2026-00892", "city": "Chicago"}],
    )
    assert st2["kind"] == "record"
    assert st2["fields"]["emp_code"] == "HREM-2026-00892"
    assert "HREM-2026-00892" in sum2

    # 3. Multi-row compact grouped table -> shows compact summarized table + numeric stats
    st3, sum3 = format_structured_result(
        "Show fee totals by category",
        ["category", "amount"],
        [{"category": "Tuition", "amount": 1000}, {"category": "Transport", "amount": 250}],
    )
    assert st3["kind"] == "table"
    assert st3["show_summary_table"] is True
    assert st3["numeric_stats"]["amount"]["sum"] == 1250.0
    assert st3["numeric_stats"]["amount"]["avg"] == 625.0
    assert "**2** records" in sum3

    # 4. Large wide SELECT * table (e.g. 100 rows x 8 cols) -> summary ONLY, NO raw table dump
    wide_rows = [
        {"id": f"01c6560cf2324d29a17c52e9c67ca9{i:02d}", "student_code": f"STU-{i:03d}", "full_name": f"Student {i}", "status": "active", "dob": None, "address": "", "created_at": "2026-12-21", "email": f"s{i}@alpha.com"}
        for i in range(100)
    ]
    st_wide, sum_wide = format_structured_result("Show students", list(wide_rows[0].keys()), wide_rows)
    assert st_wide["kind"] == "table"
    assert st_wide["show_summary_table"] is False
    assert st_wide["summary_rows"] == []
    assert st_wide["category_breakdowns"]["status"] == {"active": 100}
    assert "active (100)" in sum_wide

    # 5. Empty result
    st4, sum4 = format_structured_result("Find missing", ["id"], [])
    assert st4["kind"] == "empty"
    assert "No matching records" in sum4
