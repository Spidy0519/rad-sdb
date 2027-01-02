"""Tests for rad-sdb release features: vault, PII masking, allow-list, cancel, FK suggest, facade, ~/.rad, CLI."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from rad_sdb.agent.cancel import QueryCancellationRegistry
from rad_sdb.agent.formatter import summarize_result_with_ai
from rad_sdb.agent.providers import HotSwapAIManager
from rad_sdb.agent.sql_guard import validate_read_only_sql
from rad_sdb.apps.adapter import DatabaseAdapter
from rad_sdb.apps.cli.main import app as rad_cli
from rad_sdb.connectors.base import SourceConnectionSpec
from rad_sdb.connectors.registry import ConnectorRegistry
from rad_sdb.core.paths import ensure_rad_home
from rad_sdb.core.privacy import mask_rows_for_ai
from rad_sdb.core.secrets import DefaultSecretResolver, SecretRef
from rad_sdb.core.vault import SecretVault
from rad_sdb.intelligence.join_graph import suggest_relationships
from rad_sdb.metadata.models import (
    CatalogSnapshot,
    ColumnDef,
    DataSource,
    ObjectType,
    ProviderType,
    SchemaObject,
)
from rad_sdb.storage.migrate import upgrade_metadata_db


def test_secret_vault_encrypts_at_rest(tmp_path: Path) -> None:
    vault = SecretVault(tmp_path / "rad_home", prefer_keyring=False)
    assert vault.backend_name == "fernet_file"
    raw = "super-sensitive-db-password-42"
    vault.set_secret("db_prod", raw)
    enc_bytes = (tmp_path / "rad_home" / "secrets.enc").read_bytes()
    assert raw.encode() not in enc_bytes
    assert vault.get_secret("db_prod") == raw
    vault.delete_secret("db_prod")
    assert vault.get_secret("db_prod") is None


def test_pii_masking_and_disable_row_sharing() -> None:
    cols = ["id", "name", "email", "notes", "password"]
    rows = [
        {
            "id": 1,
            "name": "Asha",
            "email": "asha@school.example",
            "notes": "Call +1 555-234-5678 or ssn 123-45-6789",
            "password": "hashed_value",
        }
    ]
    masked, redacted_cols = mask_rows_for_ai(cols, rows)
    assert "email" in redacted_cols and "password" in redacted_cols
    assert masked[0]["email"] == "[REDACTED_PII]"
    assert masked[0]["password"] == "[REDACTED_PII]"
    assert "555-234-5678" not in masked[0]["notes"]
    assert "123-45-6789" not in masked[0]["notes"]

    # disable_row_sharing=True MUST skip LLM call completely
    mgr = HotSwapAIManager(DefaultSecretResolver())
    summary, source = summarize_result_with_ai(
        normalized_question="List users",
        structured_output={"kind": "table", "row_count": 1},
        columns=cols,
        rows=rows,
        ai_manager=mgr,
        fallback_summary="fallback-code-summary",
        disable_row_sharing=True,
    )
    assert source == "code"
    assert summary == "fallback-code-summary"


def test_sql_guard_function_allowlist() -> None:
    snap = CatalogSnapshot(
        id="snap_al",
        workspace_id="ws_1",
        source_id="src_1",
        scan_run_id="run_1",
        version_number=1,
        content_hash="h",
        objects=(
            SchemaObject(
                id="o1",
                schema_name="main",
                name="students",
                object_type=ObjectType.TABLE,
                content_hash="oh1",
                columns=(
                    ColumnDef(id="c1", name="id", ordinal_position=1, data_type="INTEGER", normalized_type="integer", is_primary_key=True, content_hash="ch1"),
                    ColumnDef(id="c2", name="name", ordinal_position=2, data_type="TEXT", normalized_type="string", content_hash="ch2"),
                ),
            ),
        ),
    )
    # Safe standard functions allowed
    assert validate_read_only_sql("SELECT COUNT(*), LOWER(name) FROM students", snap, dialect="sqlite").valid
    # Arbitrary unknown UDF blocked by strict allow-list
    bad = validate_read_only_sql("SELECT evil_custom_udf(name) FROM students", snap, dialect="sqlite")
    assert not bad.valid
    assert any("allow-list" in r for r in bad.reasons)


def test_query_cancellation_registry() -> None:
    reg = QueryCancellationRegistry()
    fired = []
    reg.register("q1")
    reg.set_callback("q1", lambda: fired.append(True))
    assert reg.active_count() == 1
    assert reg.cancel("q1") is True
    assert fired == [True]
    reg.finish("q1")
    assert reg.active_count() == 0
    assert reg.cancel("missing") is False


def test_suggest_missing_fk_relationships() -> None:
    snap = CatalogSnapshot(
        id="snap_fk",
        workspace_id="ws_1",
        source_id="src_1",
        scan_run_id="run_1",
        version_number=1,
        content_hash="h",
        objects=(
            SchemaObject(
                id="o1",
                schema_name="main",
                name="students",
                object_type=ObjectType.TABLE,
                content_hash="h1",
                columns=(
                    ColumnDef(id="c1", name="id", ordinal_position=1, data_type="INTEGER", normalized_type="integer", is_primary_key=True, content_hash="c1"),
                ),
            ),
            SchemaObject(
                id="o2",
                schema_name="main",
                name="enrollments",
                object_type=ObjectType.TABLE,
                content_hash="h2",
                columns=(
                    ColumnDef(id="c2", name="enrollment_id", ordinal_position=1, data_type="INTEGER", normalized_type="integer", is_primary_key=True, content_hash="c2"),
                    ColumnDef(id="c3", name="student_id", ordinal_position=2, data_type="INTEGER", normalized_type="integer", content_hash="c3"),
                ),
            ),
        ),
    )
    sugs = suggest_relationships(snap)
    assert len(sugs) == 1
    assert sugs[0].from_node == "main.enrollments"
    assert sugs[0].to_node == "main.students"
    assert sugs[0].status == "suggested"


def test_database_adapter_facade_on_temp_sqlite_db(tmp_path: Path) -> None:
    import sqlite3

    seed_sql = Path(__file__).resolve().parents[1] / "fixtures" / "school" / "seed_sqlite.sql"
    demo_db = tmp_path / "sample_test.sqlite"
    con = sqlite3.connect(demo_db)
    con.executescript(seed_sql.read_text(encoding="utf-8"))
    con.commit()
    con.close()
    src = DataSource(
        id="src_demo",
        workspace_id="ws_demo",
        name="school_demo",
        provider=ProviderType.SQLITE,
        database_name=str(demo_db),
        secret_ref=SecretRef(uri="none://"),
    )
    adapter = DatabaseAdapter(src)
    assert adapter.test_connection().ok is True
    snap = adapter.get_metadata()
    assert snap.object_count >= 4
    graph, _sugs = adapter.get_relationships(snap)
    assert len(graph.edges) >= 2
    cols, rows = adapter.execute("SELECT COUNT(*) AS cnt FROM students", snap)
    assert cols == ("cnt",)
    assert rows[0]["cnt"] == 3


def test_optional_snowflake_and_databricks_registered() -> None:
    reg = ConnectorRegistry()
    provs = reg.supported_providers()
    assert "snowflake" in provs
    assert "databricks" in provs
    sf = reg.create(SourceConnectionSpec(provider="snowflake", database_name="DB", host="acct", username="u"))
    dbx = reg.create(
        SourceConnectionSpec(
            provider="databricks",
            database_name="main",
            host="ws.azuredatabricks.net",
            extra_options={"http_path": "/sql/1.0/warehouses/x", "auth_mode": "oauth"},
        )
    )
    assert sf.provider == "snowflake"
    assert dbx.provider == "databricks"


def test_rad_home_non_destructive_migration_and_alembic(tmp_path: Path, monkeypatch) -> None:
    leg = tmp_path / "legacy_udb"
    leg.mkdir()
    (leg / "connections.json").write_text(json.dumps([{"name": "legacy"}]), encoding="utf-8")
    rad_dir = tmp_path / "rad_home"
    monkeypatch.setenv("RAD_HOME", str(rad_dir))

    home = ensure_rad_home(legacy_dir=leg)
    assert home == rad_dir.resolve()
    assert (home / "connections.json").is_file()
    assert (home / "version.txt").read_text(encoding="utf-8").strip() == "1"
    # Legacy folder preserved
    assert (leg / "connections.json").is_file()

    # Wheel-safe programmatic Alembic migration (zero repo-root alembic.ini dependency)
    upgrade_metadata_db(f"sqlite:///{(tmp_path / 'wheel_meta.db').as_posix()}")


def test_rad_cli_version_flag() -> None:
    runner = CliRunner()
    res = runner.invoke(rad_cli, ["--version"])
    assert res.exit_code == 0
    assert "rad-sdb 0.1.4" in res.output


def test_rad_doctor_and_auto_port_fallback(tmp_path: Path, monkeypatch) -> None:
    import socket

    from rad_sdb.apps.cli.main import _choose_port

    monkeypatch.setenv("RAD_HOME", str(tmp_path / "rad_home"))
    runner = CliRunner()
    res = runner.invoke(rad_cli, ["doctor"])
    assert res.exit_code == 0
    assert "Python" in res.output
    assert "Core runtime" in res.output
    assert "Data dir & vault" in res.output

    # Simulate a busy port and verify auto-fallback picks the next free port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        busy_port = s.getsockname()[1]
        picked = _choose_port("127.0.0.1", busy_port, auto_fallback=True)
        assert picked != busy_port
        assert picked > busy_port
