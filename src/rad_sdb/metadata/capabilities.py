"""Provider capability declaration model."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ProviderCapabilities(BaseModel, frozen=True):
    """Declares what structural metadata a database connector can discover."""

    provider: str
    schemas: bool = True
    views: bool = True
    materialized_views: bool = False
    check_constraints: bool = False
    comments: bool = False
    partial_indexes: bool = False
    enum_values: bool = False
    foreign_keys: bool = True
    unique_constraints: bool = True
    indexes: bool = True
    read_only_session_enforced: bool = True
    server_version: str | None = Field(default=None)
