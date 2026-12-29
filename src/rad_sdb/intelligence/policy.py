"""Immutable SQL authorization policy for project-scoped runtime queries.

Lives inside ``rad_sdb.intelligence`` so both ``intelligence`` (context pruning)
and ``agent`` (SQLGlot AST enforcement) share it without violating module boundaries.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ProjectSQLPolicy(BaseModel, frozen=True):
    """Deterministic server-side table and column access policy for a project request."""

    project_id: str
    allowed_tables: frozenset[str] = Field(default_factory=frozenset)
    blocked_columns: dict[str, frozenset[str]] = Field(default_factory=dict)
    allow_system_catalogs: bool = False
    max_rows: int = 200
    policy_version: str = "1"

    def is_table_allowed(self, table_name: str, schema_name: str = "") -> bool:
        """Return True iff ``table_name`` (or ``schema.table``) is explicitly allowlisted."""
        t_low = (table_name or "").strip().lower()
        s_low = (schema_name or "").strip().lower()
        if not t_low or not self.allowed_tables:
            return False
        if s_low and f"{s_low}.{t_low}" in self.allowed_tables:
            return True
        return t_low in self.allowed_tables

    def blocked_columns_for(self, table_name: str, schema_name: str = "") -> frozenset[str]:
        """Return lowercased blocked column names for the given table."""
        t_low = (table_name or "").strip().lower()
        s_low = (schema_name or "").strip().lower()
        out: set[str] = set()
        if t_low in self.blocked_columns:
            out.update(c.lower() for c in self.blocked_columns[t_low])
        if s_low and f"{s_low}.{t_low}" in self.blocked_columns:
            out.update(c.lower() for c in self.blocked_columns[f"{s_low}.{t_low}"])
        if "*" in self.blocked_columns:
            out.update(c.lower() for c in self.blocked_columns["*"])
        return frozenset(out)

    def has_blocked_columns(self, table_name: str, schema_name: str = "") -> bool:
        return bool(self.blocked_columns_for(table_name, schema_name))
