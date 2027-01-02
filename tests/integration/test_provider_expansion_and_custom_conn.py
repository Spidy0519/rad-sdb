"""Tests for the strict 6-provider allowlist, default separate metadata storage,
native MongoDB connector & read-only guard, MariaDB 10.4.x support,
vault:// secret lifecycle, and /connections/ UI.
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import django
import pytest
from django.test import Client as DjangoClient
from fastapi.testclient import TestClient

from rad_sdb.agent.mongo_guard import validate_read_only_mongo_query
from rad_sdb.apps.api.main import build_container, create_app
from rad_sdb.connectors.base import SourceConnectionSpec
from rad_sdb.connectors.custom import CustomDBConnector
from rad_sdb.connectors.databricks import DatabricksConnector
from rad_sdb.connectors.mongodb import MongoDBConnector, classify_mongo_error
from rad_sdb.connectors.mssql import MSSQLConnector
from rad_sdb.connectors.mysql import MySQLConnector, classify_mysql_error
from rad_sdb.connectors.registry import ConnectorRegistry
from rad_sdb.connectors.snowflake import SnowflakeConnector
from rad_sdb.core.config import Settings
from rad_sdb.core.db_providers import (
    ALLOWED_PROVIDER_IDS,
    PROVIDER_SPECS,
    mask_connection_url,
    parse_custom_db_url,
    parse_mongo_uri,
    validate_database_host,
)
from rad_sdb.core.errors import ConnectorError
from rad_sdb.core.secrets import DefaultSecretResolver, SecretRef
from rad_sdb.intelligence.policy import ProjectSQLPolicy
from rad_sdb.metadata.models import CatalogSnapshot, ColumnDef, ObjectType, SchemaObject


def _make_separate_app(tmp_path: Path) -> TestClient:
    settings = Settings(
        environment="test",
        storage_mode="separate",
        allow_legacy_separate=True,
        metadata_db_url=f"sqlite:///{(tmp_path / 'metadata.db').as_posix()}",
        control_db_url=f"sqlite:///{(tmp_path / 'control.db').as_posix()}",
        secret_files_dir=str(tmp_path / "secrets"),
        ai_config_path=str(tmp_path / "ai.json"),
        ai_env_path=None,
        allow_local_no_auth=True,
        prefer_os_keyring=False,
        auto_detect_schema_drift=False,
    )
    return TestClient(create_app(settings=settings))


def test_default_storage_mode_is_in_db_and_no_silent_fallback(tmp_path: Path) -> None:
    cfg = Settings(_env_file=None)
    assert cfg.storage_mode == "in_db"
    assert cfg.allow_legacy_separate is False

    bad_cfg = Settings(
        _env_file=None,
        storage_mode="invalid_mode",
        metadata_db_url=f"sqlite:///{(tmp_path / 'm.db').as_posix()}",
    )
    with pytest.raises(ValueError, match="Invalid UDB_STORAGE_MODE"):
        build_container(bad_cfg)

    unopted_sep = Settings(_env_file=None, storage_mode="separate")
    with pytest.raises(ValueError, match="UDB_ALLOW_LEGACY_SEPARATE"):
        build_container(unopted_sep)

    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")
    broken_db_cfg = Settings(
        _env_file=None,
        storage_mode="separate",
        allow_legacy_separate=True,
        metadata_db_url=f"sqlite:///{(blocker / 'meta.db').as_posix()}",
    )
    with pytest.raises(RuntimeError, match="Refusing to fall back"):
        build_container(broken_db_cfg)


def test_strict_six_provider_allowlist_and_dispatch(tmp_path: Path) -> None:
    expected = ("mysql", "mariadb", "mongodb", "mssql", "snowflake", "databricks", "custom")
    assert expected == ALLOWED_PROVIDER_IDS
    assert tuple(p.id for p in PROVIDER_SPECS) == expected
    assert all(p.metadata_storage == "separate_local" for p in PROVIDER_SPECS)

    reg = ConnectorRegistry()
    assert reg.supported_providers() == expected
    assert isinstance(reg.create(SourceConnectionSpec(provider="mysql", database_name="db")), MySQLConnector)
    assert isinstance(reg.create(SourceConnectionSpec(provider="mariadb", database_name="simple_chat")), MySQLConnector)
    assert isinstance(reg.create(SourceConnectionSpec(provider="mongodb", database_name="app")), MongoDBConnector)
    assert isinstance(reg.create(SourceConnectionSpec(provider="mssql", database_name="db")), MSSQLConnector)
    assert isinstance(reg.create(SourceConnectionSpec(provider="snowflake", database_name="ANALYTICS")), SnowflakeConnector)
    assert isinstance(reg.create(SourceConnectionSpec(provider="databricks", database_name="main")), DatabricksConnector)
    assert isinstance(reg.create(SourceConnectionSpec(provider="custom", database_name="db")), CustomDBConnector)

    for removed in ("postgres", "neon", "supabase", "duckdb", "oracle", "bigquery", "redshift", "cockroachdb"):
        with pytest.raises(ConnectorError, match="Unsupported provider"):
            reg.create(SourceConnectionSpec(provider=removed, database_name="db"))

    client = _make_separate_app(tmp_path)
    p_resp = client.get("/api/v1/providers")
    assert p_resp.status_code == 200
    assert p_resp.json()["providers"] == list(expected)

    cat_resp = client.get("/api/v1/providers/catalog")
    assert cat_resp.status_code == 200
    assert [p["id"] for p in cat_resp.json()["providers"]] == list(expected)

    # Removed providers rejected by API validation
    for removed in ("postgres", "neon", "supabase", "duckdb", "oracle", "bigquery", "redshift"):
        bad = client.post(
            "/api/v1/sources",
            json={"name": f"bad-{removed}", "provider": removed, "database_name": "test"},
        )
        assert bad.status_code == 422


def test_custom_db_url_parsing_and_end_to_end_test_config(tmp_path: Path) -> None:
    parsed = parse_custom_db_url(
        "postgresql+psycopg://ro_user:P%40ss%23word@db.example.com:5433/analytics?sslmode=require"
    )
    assert parsed["engine_family"] == "postgres"
    assert parsed["host"] == "db.example.com"
    assert parsed["port"] == 5433
    assert parsed["database_name"] == "analytics"
    assert parsed["username"] == "ro_user"
    assert parsed["password"] == "P@ss#word"
    assert "P@ss#word" not in parsed["masked_url"]
    assert "***" in parsed["masked_url"]

    # Cross-platform SQLite URL parsing: preserve POSIX absolute leading '/'
    assert parse_custom_db_url("sqlite:////tmp/rad_demo.db")["database_name"] == "/tmp/rad_demo.db"
    assert parse_custom_db_url("sqlite:///C:/tmp/rad_demo.db")["database_name"] == "C:/tmp/rad_demo.db"
    assert parse_custom_db_url("sqlite:///./rel_demo.db")["database_name"] == "./rel_demo.db"
    assert parse_custom_db_url("sqlite:///:memory:")["database_name"] == ":memory:"

    for bad_url in (
        "",
        "file:///etc/passwd",
        "http://example.com/db",
        "postgresql://user:pw@169.254.169.254/db",
        "unknown_dialect://user:pw@db.example.com/db",
    ):
        with pytest.raises(ValueError):
            parse_custom_db_url(bad_url)

    import sqlite3

    db_file = tmp_path / "custom_demo.db"
    con = sqlite3.connect(db_file)
    con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
    con.commit()
    con.close()

    client = _make_separate_app(tmp_path)
    tc = client.post(
        "/api/v1/sources/test-config",
        json={"provider": "custom", "connection_url": f"sqlite:///{db_file.as_posix()}"},
    )
    assert tc.status_code == 200
    assert tc.json()["ok"] is True
    assert "No metadata tables written" in tc.json()["message"]

    created = client.post(
        "/api/v1/sources",
        json={
            "name": "Custom Masked",
            "provider": "custom",
            "connection_url": "postgresql+psycopg://ro_user:MySecret99@db.example.com:5432/analytics",
        },
    )
    assert created.status_code == 201
    body = created.json()
    assert "MySecret99" not in created.text
    assert body["secret_ref"]["uri"] == f"vault://db_src:{body['id']}"
    assert "***" in body["extra_options"]["masked_url"]


def test_mongo_uri_parsing_masking_and_ssrf_guards() -> None:
    parsed = parse_mongo_uri(
        "mongodb://ro_user:P%40ss%23word@127.0.0.1:27018/app_db?authSource=admin"
    )
    assert parsed["scheme"] == "mongodb"
    assert parsed["host"] == "127.0.0.1"
    assert parsed["port"] == 27018
    assert parsed["database_name"] == "app_db"
    assert parsed["username"] == "ro_user"
    assert parsed["password"] == "P@ss#word"
    assert parsed["auth_source"] == "admin"
    assert "P@ss#word" not in parsed["masked_url"]
    assert "***" in parsed["masked_url"]

    assert "***" in mask_connection_url("mongodb+srv://admin:topsecret@cluster.example.net/db")
    assert "topsecret" not in mask_connection_url("mongodb+srv://admin:topsecret@cluster.example.net/db")

    for bad_uri in (
        "",
        "http://127.0.0.1:27017/db",
        "postgresql://user:pw@127.0.0.1/db",
        "mongodb://user:pw@169.254.169.254:27017/db",
        "mongodb://user:pw@metadata.google.internal:27017/db",
    ):
        with pytest.raises(ValueError):
            parse_mongo_uri(bad_uri)

    with pytest.raises(ValueError):
        validate_database_host("169.254.169.254")


def test_mongodb_connector_introspection_and_read_only_guard(monkeypatch: Any) -> None:
    sample_docs = [
        {
            "_id": "doc_1",
            "user": {"name": "Alice", "email": "alice@example.com"},
            "items": [{"sku": "A1", "qty": 2}],
            "active": True,
        },
        {
            "_id": "doc_2",
            "user": {"name": "Bob", "age": 31},
            "items": [{"sku": "B2", "qty": 1}],
            "active": False,
        },
    ]

    class _FakeCursor:
        def __init__(self, docs: list[dict[str, Any]]) -> None:
            self._docs = docs

        def limit(self, n: int) -> list[dict[str, Any]]:
            return self._docs[:n]

    class _FakeColl:
        def find(self, _filter: dict[str, Any]) -> _FakeCursor:
            return _FakeCursor(sample_docs)

        def index_information(self) -> dict[str, Any]:
            return {"_id_": {"key": [("_id", 1)], "unique": True}}

    class _FakeDB:
        def list_collection_names(self) -> list[str]:
            return ["orders", "system.indexes"]

        def __getitem__(self, name: str) -> _FakeColl:
            return _FakeColl()

    class _FakeAdmin:
        def command(self, cmd: str) -> dict[str, Any]:
            assert cmd == "ping"
            return {"ok": 1}

    class _FakeClient:
        admin = _FakeAdmin()

        def server_info(self) -> dict[str, Any]:
            return {"version": "7.0.12"}

        def list_database_names(self) -> list[str]:
            return ["admin", "local", "shop"]

        def __getitem__(self, name: str) -> _FakeDB:
            return _FakeDB()

        def close(self) -> None:
            return None

    fake_mod = types.ModuleType("pymongo")
    fake_mod.MongoClient = lambda *a, **kw: _FakeClient()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pymongo", fake_mod)

    conn = MongoDBConnector(
        SourceConnectionSpec(
            provider="mongodb",
            database_name="shop",
            host="127.0.0.1",
            port=27017,
            extra_options={"sample_size": 50},
        ),
        DefaultSecretResolver(),
    )
    res = conn.test_connection()
    assert res.ok is True
    assert res.server_version == "7.0.12"
    assert conn.list_schemas() == ["shop"]
    assert conn.discover_objects("shop") == [("orders", "table")]

    obj = conn.introspect_object("shop", "orders", "table")
    col_names = {c.name for c in obj.columns}
    assert "_id" in col_names
    assert "user.name" in col_names
    assert "user.age" in col_names
    assert "items[].sku" in col_names
    assert any(idx.name == "_id_" and idx.unique for idx in obj.indexes)
    conn.close()

    # Validate Mongo read-only guard
    snap = CatalogSnapshot(
        id="snap_1",
        workspace_id="ws_default",
        source_id="src_1",
        scan_run_id="run_1",
        version_number=1,
        objects=(
            SchemaObject(
                id="obj_1",
                schema_name="shop",
                name="orders",
                object_type=ObjectType.TABLE,
                columns=(ColumnDef(id="c1", name="_id", ordinal_position=1, data_type="string", normalized_type="string"),),
            ),
        ),
    )
    ok_find = validate_read_only_mongo_query(
        {"collection": "orders", "operation": "find", "filter": {"active": True}},
        snap,
        max_rows=50,
    )
    assert ok_find.valid is True
    assert ok_find.normalized_query["limit"] == 50

    for bad_q in (
        {"collection": "orders", "operation": "delete_many", "filter": {}},
        {"collection": "orders", "operation": "insert_one", "document": {}},
        {"collection": "orders", "operation": "drop"},
        {"collection": "orders", "operation": "find", "filter": {"$where": "this.x > 1"}},
        {"collection": "orders", "operation": "aggregate", "pipeline": [{"$out": "evil"}]},
        {"collection": "orders", "operation": "aggregate", "pipeline": [{"$merge": "evil"}]},
        {"collection": "system.users", "operation": "find"},
        {"collection": "_udb_workspaces", "operation": "find"},
        {"collection": "missing_coll", "operation": "find"},
    ):
        assert validate_read_only_mongo_query(bad_q, snap).valid is False

    pol = ProjectSQLPolicy(
        project_id="proj_test",
        allowed_tables=frozenset({"orders"}),
        blocked_columns={"orders": frozenset({"email"})},
    )
    pol_res = validate_read_only_mongo_query(
        {"collection": "orders", "operation": "find"},
        snap,
        sql_policy=pol,
    )
    assert pol_res.valid is True
    assert pol_res.normalized_query["projection"]["email"] == 0

    assert "Invalid MongoDB credentials" in classify_mongo_error(Exception("Authentication failed"))


def test_mariadb_104_read_only_grants_and_error_classification() -> None:
    conn = MySQLConnector(
        SourceConnectionSpec(
            provider="mariadb",
            database_name="simple_chat",
            host="127.0.0.1",
            port=3306,
            username="rad_reader",
            secret_ref=SecretRef(uri="none://"),
        ),
        DefaultSecretResolver(),
    )
    mock_engine = MagicMock()
    mock_conn = MagicMock()
    mock_engine.connect.return_value.__enter__.return_value = mock_conn
    mock_conn.execute.return_value.all.return_value = [
        ("GRANT USAGE ON *.* TO `rad_reader`@`localhost` IDENTIFIED BY PASSWORD '*hash'",),
        ("GRANT SELECT ON `simple_chat`.* TO `rad_reader`@`localhost`",),
    ]
    assert conn._check_read_only_grants(mock_engine) is True

    mock_conn.execute.return_value.all.return_value = [
        ("GRANT SELECT, CREATE ON `simple_chat`.* TO `rad_reader`@`localhost`",),
    ]
    assert conn._check_read_only_grants(mock_engine) is False

    assert "database access denied (1044)" in classify_mysql_error(Exception("1044 Access denied for user 'rad_reader'@'localhost' to database 'agent'"), label="MariaDB")
    assert "invalid credentials (1045)" in classify_mysql_error(Exception("1045 Access denied"), label="MariaDB")
    assert "database not found (1049)" in classify_mysql_error(Exception("1049 Unknown database"), label="MariaDB")
    assert "insufficient read permissions" in classify_mysql_error(Exception("1142 CREATE command denied"), label="MariaDB")
    assert "host unreachable" in classify_mysql_error(Exception("2003 Can't connect"), label="MariaDB")
    assert "timeout" in classify_mysql_error(Exception("2013 Lost connection timed out"), label="MariaDB")
    assert "SSL/TLS" in classify_mysql_error(Exception("SSL certificate verify failed"), label="MariaDB")


def test_api_vault_secret_encryption_and_cleanup_on_delete(tmp_path: Path) -> None:
    client = _make_separate_app(tmp_path)
    resp = client.post(
        "/api/v1/sources",
        json={
            "name": "Local MariaDB",
            "provider": "mariadb",
            "database_name": "simple_chat",
            "host": "127.0.0.1",
            "port": 3306,
            "username": "rad_reader",
            "password": "my-secret-password-123",
        },
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    src_id = created["id"]
    assert created["storage_mode"] == "separate"
    assert created["secret_ref"]["uri"] == f"vault://db_src:{src_id}"
    assert "my-secret-password-123" not in resp.text

    # Delete removes source AND cleans up secret from SecretVault
    del_resp = client.delete(f"/api/v1/sources/{src_id}")
    assert del_resp.status_code == 200
    assert client.app.state.secret_vault.get_secret(f"db_src:{src_id}") is None  # type: ignore[attr-defined]


def test_dashboard_connections_ui_shows_only_six_providers(tmp_path: Path) -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rad_sdb.apps.dashboard.settings")
    django.setup()
    api_client = _make_separate_app(tmp_path)
    from rad_sdb.sdk.client import UDBClient

    def _mock_client() -> UDBClient:
        u = UDBClient(base_url="http://testserver", workspace_id="ws_default")
        u._client = api_client  # type: ignore[assignment]
        return u

    dc = DjangoClient()
    with patch("rad_sdb.apps.dashboard.views._client", side_effect=lambda: _mock_client()):
        r = dc.get("/connections/")
        assert r.status_code == 200
        html = r.content.decode("utf-8")
        for kept in ("MySQL", "MariaDB", "MongoDB", "Microsoft SQL Server", "Snowflake", "Databricks", "Custom DB"):
            assert kept in html
        for removed in ("Neon", "Supabase", "CockroachDB", "Amazon RDS", "Amazon Aurora", "PlanetScale", "BigQuery"):
            assert removed not in html
        assert "No separate <code>metadata.db</code>" in html


def test_sync_metadata_detects_drift_merges_and_reports_summary(tmp_path: Path) -> None:
    import sqlite3

    db_file = tmp_path / "sync_demo.db"
    con = sqlite3.connect(db_file)
    con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    con.commit()
    con.close()

    client = _make_separate_app(tmp_path)
    created = client.post(
        "/api/v1/sources",
        json={"name": "SyncDemo", "provider": "sqlite", "database_name": str(db_file)},
    )
    assert created.status_code == 201
    src_id = created.json()["id"]

    # First sync creates v1
    s1 = client.post(f"/api/v1/sources/{src_id}/sync")
    assert s1.status_code == 200
    d1 = s1.json()
    assert d1["ok"] is True
    assert d1["status"] == "synced"
    assert d1["changed"] is True
    assert d1["added_tables"] == 1
    assert d1["total_tables"] == 1

    # Immediate second sync detects zero changes -> up_to_date
    s2 = client.post(f"/api/v1/sources/{src_id}/sync")
    assert s2.status_code == 200
    d2 = s2.json()
    assert d2["ok"] is True
    assert d2["status"] == "up_to_date"
    assert d2["changed"] is False

    # Add a new table + column to source DB -> sync detects drift & creates v2
    con = sqlite3.connect(db_file)
    con.execute("ALTER TABLE users ADD COLUMN email TEXT")
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER)")
    con.commit()
    con.close()

    s3 = client.post(f"/api/v1/sources/{src_id}/sync")
    assert s3.status_code == 200
    d3 = s3.json()
    assert d3["ok"] is True
    assert d3["status"] == "synced"
    assert d3["changed"] is True
    assert d3["added_tables"] == 1
    assert d3["changed_tables"] == 1
    assert d3["total_tables"] == 2
    assert d3["version_number"] == 2

    # Verify zero _udb_* tables were created in source DB
    con = sqlite3.connect(db_file)
    tbls = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    con.close()
    assert not any(t.startswith("_udb_") for t in tbls)
