"""Unified high-level database adapter facade: test_connection, get_metadata, get_relationships, validate, execute."""

from __future__ import annotations

from typing import Any

from rad_sdb.agent.executor import execute_read_only_query
from rad_sdb.agent.sql_guard import SQLValidationResult, validate_read_only_sql
from rad_sdb.connectors.base import ConnectionTestResult, SourceConnectionSpec, SourceConnector
from rad_sdb.connectors.registry import ConnectorRegistry
from rad_sdb.intelligence.join_graph import (
    JoinGraph,
    SuggestedRelationship,
    build_join_graph,
    suggest_relationships,
)
from rad_sdb.metadata.models import CatalogSnapshot, DataSource
from rad_sdb.metadata.scanner import scan_source


class DatabaseAdapter:
    """Common interface over all RAD-SDB connectors (SQLite, MySQL, Postgres, MSSQL, Snowflake, Databricks)."""

    def __init__(
        self,
        source: DataSource,
        *,
        registry: ConnectorRegistry | None = None,
    ) -> None:
        self.source = source
        self._registry = registry or ConnectorRegistry()

    def _spec(self) -> SourceConnectionSpec:
        return SourceConnectionSpec(
            provider=self.source.provider.value,
            database_name=self.source.database_name,
            host=self.source.host,
            port=self.source.port,
            username=self.source.username,
            secret_ref=self.source.secret_ref,
            include_schemas=self.source.include_schemas,
            exclude_schemas=self.source.exclude_schemas,
            extra_options=dict(self.source.extra_options or {}),
        )

    def _connector(self) -> SourceConnector:
        return self._registry.create(self._spec())

    def test_connection(self) -> ConnectionTestResult:
        conn = self._connector()
        try:
            return conn.test_connection()
        finally:
            conn.close()

    def get_metadata(
        self, *, scan_run_id: str = "run_direct", version_number: int = 1
    ) -> CatalogSnapshot:
        snap, _ro = scan_source(
            self.source,
            registry=self._registry,
            scan_run_id=scan_run_id,
            version_number=version_number,
        )
        return snap

    def get_relationships(
        self, snapshot: CatalogSnapshot, *, include_suggestions: bool = True
    ) -> tuple[JoinGraph, list[SuggestedRelationship]]:
        graph = build_join_graph(snapshot)
        suggestions = suggest_relationships(snapshot) if include_suggestions else []
        return graph, suggestions

    def validate(
        self, sql: str, snapshot: CatalogSnapshot, *, max_rows: int = 200
    ) -> SQLValidationResult:
        return validate_read_only_sql(
            sql, snapshot, dialect=self.source.provider.value, max_rows=max_rows
        )

    def execute(
        self,
        sql: str,
        snapshot: CatalogSnapshot,
        *,
        max_rows: int = 200,
        timeout_seconds: float = 15.0,
        query_id: str | None = None,
    ) -> tuple[tuple[str, ...], tuple[dict[str, Any], ...]]:
        res = self.validate(sql, snapshot, max_rows=max_rows)
        if not res.valid:
            raise ValueError(f"Query rejected by SQL safety guard: {'; '.join(res.reasons)}")
        return execute_read_only_query(
            self.source,
            res.normalized_sql,
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
            query_id=query_id,
        )
