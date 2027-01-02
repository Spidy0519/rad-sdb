"""End-to-end tests for Snowflake & Databricks connectors, API extra_options, executor, and UI wizard."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from typing import Any

import django
from fastapi.testclient import TestClient

from rad_sdb.agent.executor import execute_read_only_query
from rad_sdb.apps.api.main import create_app
from rad_sdb.connectors.base import SourceConnectionSpec
from rad_sdb.connectors.databricks import DatabricksConnector
from rad_sdb.connectors.snowflake import SnowflakeConnector
from rad_sdb.core.config import Settings
from rad_sdb.core.errors import ConnectorError
from rad_sdb.core.secrets import DefaultSecretResolver, SecretRef
from rad_sdb.metadata.models import DataSource, ProviderType


class _FakeCursor:
    def __init__(self, rows: list[tuple[Any, ...]], desc: list[tuple[str, ...]] | None = None) -> None:
        self._rows = rows
        self.description = desc or [("COL_1",)]
        self.last_sql = ""
        self.cancelled = False

    def execute(self, sql: str, params: Any = None) -> None:
        self.last_sql = sql
        low = sql.lower()
        if "current_version" in low:
            self._rows = [("8.42.0",)]
            self.description = [("VER",)]
        elif "show schemas" in low:
            self._rows = [("2026-01-01", "ANALYTICS", "main"), ("2026-01-01", "INFORMATION_SCHEMA", "main")]
        elif "information_schema.tables" in low:
            self._rows = [("ORDERS", "BASE TABLE"), ("ORDER_VIEW", "VIEW")]
        elif "information_schema.columns" in low and "ordinal_position" in low and ("and table_name" in low):
            self._rows = [
                ("ORDER_ID", 1, "NUMBER", "NO", None, "Primary key"),
                ("TOTAL_AMT", 2, "DECIMAL", "YES", "0", "Amount"),
            ]
        elif "information_schema.columns" in low:
            self._rows = [("ANALYTICS", "ORDERS", "ORDER_ID", "NUMBER", "NO")]

    def fetchone(self) -> tuple[Any, ...]:
        return self._rows[0] if self._rows else ("",)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        return list(self._rows[:size])

    def cancel(self) -> None:
        self.cancelled = True

    def close(self) -> None:
        return None

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class _FakeConn:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.rows = rows or [(1, "ok"), (2, "ok"), (3, "ok")]
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self.rows, desc=[("ID",), ("STATUS",)])

    def close(self) -> None:
        self.closed = True


def _install_fake_snowflake(monkeypatch: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    sf_pkg = types.ModuleType("snowflake")
    sf_conn = types.ModuleType("snowflake.connector")

    def _connect(**kwargs: Any) -> _FakeConn:
        calls.append(kwargs)
        return _FakeConn()

    sf_conn.connect = _connect  # type: ignore[attr-defined]
    sf_pkg.connector = sf_conn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "snowflake", sf_pkg)
    monkeypatch.setitem(sys.modules, "snowflake.connector", sf_conn)
    return calls


def _install_fake_databricks(monkeypatch: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    db_pkg = types.ModuleType("databricks")
    db_sql = types.ModuleType("databricks.sql")

    def _connect(**kwargs: Any) -> _FakeConn:
        calls.append(kwargs)
        return _FakeConn()

    db_sql.connect = _connect  # type: ignore[attr-defined]
    db_pkg.sql = db_sql  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "databricks", db_pkg)
    monkeypatch.setitem(sys.modules, "databricks.sql", db_sql)
    return calls


def test_snowflake_missing_driver_message(monkeypatch: Any) -> None:
    monkeypatch.setitem(sys.modules, "snowflake", None)
    monkeypatch.setitem(sys.modules, "snowflake.connector", None)
    conn = SnowflakeConnector(
        SourceConnectionSpec(
            provider="snowflake",
            database_name="ANALYTICS",
            host="xy12345.us-east-1",
            username="analyst",
            extra_options={"account": "xy12345.us-east-1", "auth_mode": "oauth"},
        ),
        DefaultSecretResolver(),
    )
    try:
        try:
            conn._get_conn()
            raise AssertionError("Expected ConnectorError when driver is missing")
        except ConnectorError as exc:
            assert "rad-sdb[snowflake]" in str(exc)
    finally:
        conn.close()


def test_databricks_missing_driver_message(monkeypatch: Any) -> None:
    monkeypatch.setitem(sys.modules, "databricks", None)
    monkeypatch.setitem(sys.modules, "databricks.sql", None)
    conn = DatabricksConnector(
        SourceConnectionSpec(
            provider="databricks",
            database_name="main",
            host="adb-123.azuredatabricks.net",
            extra_options={"http_path": "/sql/1.0/warehouses/x", "auth_mode": "oauth"},
        ),
        DefaultSecretResolver(),
    )
    try:
        try:
            conn._get_conn()
            raise AssertionError("Expected ConnectorError when driver is missing")
        except ConnectorError as exc:
            assert "rad-sdb[databricks]" in str(exc)
    finally:
        conn.close()


def test_snowflake_and_databricks_api_scan_and_execute(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("RAD_HOME", str(tmp_path / "rad_home"))
    monkeypatch.setenv("SF_TEST_OAUTH", "fake-oauth-tok")
    monkeypatch.setenv("DBX_TEST_PAT", "fake-pat-tok")
    sf_calls = _install_fake_snowflake(monkeypatch)
    dbx_calls = _install_fake_databricks(monkeypatch)

    cfg = Settings(
        storage_mode="in_db",
        allow_sidecar_catalog=True,
        connections_registry_path=str(tmp_path / "connections.json"),
        ai_env_path=None,
        ai_config_path=None,
        auto_detect_schema_drift=False,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        # Create Snowflake source with extra_options
        r_sf = client.post(
            "/api/v1/sources",
            json={
                "name": "sf_prod",
                "provider": "snowflake",
                "database_name": "ANALYTICS",
                "host": "xy12345.us-east-1",
                "username": "analyst_ro",
                "secret_ref_uri": "env://SF_TEST_OAUTH",
                "extra_options": {
                    "account": "xy12345.us-east-1",
                    "warehouse": "COMPUTE_WH",
                    "role": "ANALYST_RO",
                    "auth_mode": "oauth",
                },
            },
        )
        assert r_sf.status_code == 201, r_sf.text
        sf_id = r_sf.json()["id"]
        assert "catalogs" in r_sf.json()["meta_location"]

        t_sf = client.post(f"/api/v1/sources/{sf_id}/test")
        assert t_sf.status_code == 200 and t_sf.json()["ok"] is True
        assert sf_calls[0]["authenticator"] == "oauth"
        assert sf_calls[0]["warehouse"] == "COMPUTE_WH"

        s_sf = client.post(f"/api/v1/sources/{sf_id}/scans", json={"trigger": "manual"})
        assert s_sf.status_code == 201
        assert s_sf.json()["scan_run"]["status"] == "succeeded"

        # Create Databricks source with extra_options
        r_dbx = client.post(
            "/api/v1/sources",
            json={
                "name": "dbx_uc",
                "provider": "databricks",
                "database_name": "main",
                "host": "adb-123.azuredatabricks.net",
                "secret_ref_uri": "env://DBX_TEST_PAT",
                "extra_options": {
                    "http_path": "/sql/1.0/warehouses/wh1",
                    "catalog": "main",
                    "auth_mode": "token",
                },
            },
        )
        assert r_dbx.status_code == 201, r_dbx.text
        dbx_id = r_dbx.json()["id"]
        t_dbx = client.post(f"/api/v1/sources/{dbx_id}/test")
        assert t_dbx.status_code == 200 and t_dbx.json()["ok"] is True
        assert dbx_calls[0]["http_path"] == "/sql/1.0/warehouses/wh1"
        assert dbx_calls[0]["catalog"] == "main"

    # Read-only executor caps rows cleanly on both cloud warehouses
    sf_src = DataSource(
        id="sf_1",
        workspace_id="ws_default",
        name="sf",
        provider=ProviderType.SNOWFLAKE,
        host="xy12345.us-east-1",
        database_name="ANALYTICS",
        username="analyst",
        secret_ref=SecretRef(uri="env://SF_TEST_OAUTH"),
        extra_options={"account": "xy12345.us-east-1", "auth_mode": "oauth"},
    )
    cols, rows = execute_read_only_query(sf_src, "SELECT ID, STATUS FROM ORDERS", max_rows=2)
    assert cols == ("ID", "STATUS")
    assert len(rows) == 2

    dbx_src = DataSource(
        id="dbx_1",
        workspace_id="ws_default",
        name="dbx",
        provider=ProviderType.DATABRICKS,
        host="adb-123.azuredatabricks.net",
        database_name="main",
        secret_ref=SecretRef(uri="env://DBX_TEST_PAT"),
        extra_options={"http_path": "/sql/1.0/warehouses/wh1", "auth_mode": "token"},
    )
    cols2, rows2 = execute_read_only_query(dbx_src, "SELECT ID, STATUS FROM ORDERS", max_rows=2)
    assert cols2 == ("ID", "STATUS")
    assert len(rows2) == 2


def test_connection_wizard_enables_snowflake_and_databricks(monkeypatch: Any) -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rad_sdb.apps.dashboard.settings")
    django.setup()
    from django.test import Client

    from rad_sdb.apps.dashboard import views

    class _StubClient:
        def __enter__(self) -> _StubClient:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def list_sources(self) -> list[dict[str, Any]]:
            return []

        def list_providers(self) -> list[str]:
            return ["sqlite", "postgres", "mysql", "mssql", "snowflake", "databricks"]

        def list_review_queue(self, **_: Any) -> list[dict[str, Any]]:
            return []

        def get_ai_config(self) -> dict[str, Any]:
            return {"config": {"provider": "builtin", "model": "v1"}, "has_api_key": False}

    monkeypatch.setattr(views, "_client", lambda: _StubClient())
    resp = Client().get("/connections/")
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert 'data-pick-db="snowflake"' in html
    assert 'data-pick-db="databricks"' in html
    assert "Planned (MVP 4)" not in html
    assert 'id="db-snowflake-fields"' in html
    assert 'id="db-databricks-fields"' in html
