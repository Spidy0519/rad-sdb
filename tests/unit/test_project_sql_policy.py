"""Unit tests for ProjectSQLPolicy enforcement in SQLGlot AST guard and context builder."""

from __future__ import annotations

from rad_sdb.agent.sql_guard import validate_read_only_sql
from rad_sdb.intelligence.context_builder import build_context_packet
from rad_sdb.intelligence.policy import ProjectSQLPolicy
from rad_sdb.metadata.models import CatalogSnapshot, ColumnDef, ObjectType, SchemaObject


def _sample_snapshot() -> CatalogSnapshot:
    return CatalogSnapshot(
        id="snap_test_01",
        workspace_id="ws_default",
        source_id="src_test_01",
        scan_run_id="run_01",
        version_number=1,
        content_hash="a" * 64,
        objects=(
            SchemaObject(
                id="obj_orders",
                schema_name="main",
                name="orders",
                object_type=ObjectType.TABLE,
                content_hash="b" * 64,
                columns=(
                    ColumnDef(id="c1", name="id", ordinal_position=1, data_type="INTEGER", normalized_type="integer", is_primary_key=True, content_hash="1" * 64),
                    ColumnDef(id="c2", name="customer_id", ordinal_position=2, data_type="INTEGER", normalized_type="integer", content_hash="2" * 64),
                    ColumnDef(id="c3", name="total", ordinal_position=3, data_type="REAL", normalized_type="decimal", content_hash="3" * 64),
                ),
            ),
            SchemaObject(
                id="obj_users",
                schema_name="main",
                name="users",
                object_type=ObjectType.TABLE,
                content_hash="c" * 64,
                columns=(
                    ColumnDef(id="c4", name="id", ordinal_position=1, data_type="INTEGER", normalized_type="integer", is_primary_key=True, content_hash="4" * 64),
                    ColumnDef(id="c5", name="name", ordinal_position=2, data_type="TEXT", normalized_type="string", content_hash="5" * 64),
                    ColumnDef(id="c6", name="password_hash", ordinal_position=3, data_type="TEXT", normalized_type="string", content_hash="6" * 64),
                ),
            ),
            SchemaObject(
                id="obj_secrets",
                schema_name="main",
                name="payroll_secrets",
                object_type=ObjectType.TABLE,
                content_hash="d" * 64,
                columns=(
                    ColumnDef(id="c7", name="id", ordinal_position=1, data_type="INTEGER", normalized_type="integer", is_primary_key=True, content_hash="7" * 64),
                    ColumnDef(id="c8", name="salary", ordinal_position=2, data_type="REAL", normalized_type="decimal", content_hash="8" * 64),
                ),
            ),
        ),
    )


def test_empty_allowlist_fails_closed() -> None:
    snap = _sample_snapshot()
    policy = ProjectSQLPolicy(project_id="proj_1", allowed_tables=frozenset())
    res = validate_read_only_sql("SELECT id FROM orders", snap, sql_policy=policy)
    assert not res.valid
    assert any("allowlist is empty" in r.lower() for r in res.reasons)


def test_allows_only_allowlisted_tables() -> None:
    snap = _sample_snapshot()
    policy = ProjectSQLPolicy(project_id="proj_1", allowed_tables=frozenset({"orders"}))
    ok = validate_read_only_sql("SELECT id, total FROM orders", snap, sql_policy=policy)
    assert ok.valid
    assert "project_table_allowlist_passed" in ok.ast_checks

    bad_direct = validate_read_only_sql("SELECT id, salary FROM payroll_secrets", snap, sql_policy=policy)
    assert not bad_direct.valid
    assert any("not permitted" in r.lower() for r in bad_direct.reasons)

    bad_join = validate_read_only_sql(
        "SELECT o.id FROM orders o JOIN payroll_secrets p ON p.id = o.id",
        snap,
        sql_policy=policy,
    )
    assert not bad_join.valid

    bad_cte = validate_read_only_sql(
        "WITH s AS (SELECT id FROM payroll_secrets) SELECT id FROM s",
        snap,
        sql_policy=policy,
    )
    assert not bad_cte.valid

    bad_subq = validate_read_only_sql(
        "SELECT id FROM orders WHERE id IN (SELECT id FROM payroll_secrets)",
        snap,
        sql_policy=policy,
    )
    assert not bad_subq.valid


def test_blocks_sensitive_columns_and_wildcards() -> None:
    snap = _sample_snapshot()
    policy = ProjectSQLPolicy(
        project_id="proj_1",
        allowed_tables=frozenset({"users"}),
        blocked_columns={"users": frozenset({"password_hash"})},
    )
    assert validate_read_only_sql("SELECT id, name FROM users", snap, sql_policy=policy).valid
    assert not validate_read_only_sql("SELECT password_hash FROM users", snap, sql_policy=policy).valid
    assert not validate_read_only_sql("SELECT u.password_hash FROM users u", snap, sql_policy=policy).valid
    assert not validate_read_only_sql("SELECT * FROM users", snap, sql_policy=policy).valid
    assert not validate_read_only_sql("SELECT u.* FROM users u", snap, sql_policy=policy).valid
    assert not validate_read_only_sql(
        "SELECT password_hash FROM users JOIN (SELECT 1 AS x) sub ON 1 = 1",
        snap,
        sql_policy=policy,
    ).valid


def test_blocks_system_catalogs_and_ignores_string_literals() -> None:
    snap = _sample_snapshot()
    policy = ProjectSQLPolicy(
        project_id="proj_1",
        allowed_tables=frozenset({"orders"}),
        allow_system_catalogs=False,
    )
    sys_res = validate_read_only_sql("SELECT name FROM sqlite_master", snap, sql_policy=policy)
    assert not sys_res.valid
    assert any("system catalog" in r.lower() for r in sys_res.reasons)

    lit_res = validate_read_only_sql(
        "SELECT id, 'payroll_secrets' AS payroll_secrets FROM orders",
        snap,
        sql_policy=policy,
    )
    assert lit_res.valid

    # Default single-user behavior (sql_policy=None) unchanged
    assert validate_read_only_sql("SELECT name FROM sqlite_master", snap).valid


def test_context_builder_prunes_disallowed_tables_and_blocked_columns() -> None:
    snap = _sample_snapshot()
    policy = ProjectSQLPolicy(
        project_id="proj_1",
        allowed_tables=frozenset({"users"}),
        blocked_columns={"users": frozenset({"password_hash"})},
    )
    pkt = build_context_packet(snap, [], question="users orders payroll", sql_policy=policy)
    tbl_names = [t.qualified_name.split(".")[-1] for t in pkt.tables]
    assert tbl_names == ["users"]
    col_names = [c.name for c in pkt.tables[0].columns]
    assert "name" in col_names
    assert "password_hash" not in col_names
