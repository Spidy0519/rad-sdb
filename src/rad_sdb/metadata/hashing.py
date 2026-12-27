"""Deterministic type normalization and SHA-256 content hashing."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

_TYPE_ALIASES = {
    "int": "integer",
    "int4": "integer",
    "int2": "smallint",
    "int8": "bigint",
    "bool": "boolean",
    "tinyint(1)": "boolean",
    "character varying": "varchar",
    "character": "char",
    "double precision": "double",
    "decimal": "numeric",
    "timestamptz": "timestamp",
    "datetime": "timestamp",
}


def normalize_type(raw_type: str) -> str:
    """Normalize provider-specific SQL type strings for cross-dialect comparison."""
    cleaned = raw_type.strip().lower()
    if cleaned in _TYPE_ALIASES:
        return _TYPE_ALIASES[cleaned]
    base = re.split(r"[\s(]", cleaned, maxsplit=1)[0]
    return _TYPE_ALIASES.get(base, base)


def canonical_hash(payload: Any) -> str:
    """SHA-256 hex digest over deterministic sorted JSON representation."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def hash_column(
    *,
    name: str,
    normalized_type: str,
    nullable: bool,
    default_expr: str | None,
    is_primary_key: bool,
    comment: str | None,
    enum_values: tuple[str, ...],
) -> str:
    return canonical_hash(
        {
            "name": name,
            "normalized_type": normalized_type,
            "nullable": nullable,
            "default_expr": default_expr,
            "is_primary_key": is_primary_key,
            "comment": comment,
            "enum_values": list(enum_values),
        }
    )


def hash_constraint(
    *,
    constraint_type: str,
    name: str | None,
    columns: tuple[str, ...],
    referred_schema: str | None,
    referred_table: str | None,
    referred_columns: tuple[str, ...],
    check_expr: str | None,
) -> str:
    return canonical_hash(
        {
            "constraint_type": constraint_type,
            "name": name,
            "columns": list(columns),
            "referred_schema": referred_schema,
            "referred_table": referred_table,
            "referred_columns": list(referred_columns),
            "check_expr": check_expr,
        }
    )


def hash_index(
    *,
    name: str,
    columns: tuple[str, ...],
    unique: bool,
    where_expr: str | None,
) -> str:
    return canonical_hash(
        {
            "name": name,
            "columns": list(columns),
            "unique": unique,
            "where_expr": where_expr,
        }
    )


def hash_object(
    *,
    schema_name: str,
    name: str,
    object_type: str,
    comment: str | None,
    column_hashes: list[str],
    constraint_hashes: list[str],
    index_hashes: list[str],
) -> str:
    return canonical_hash(
        {
            "schema_name": schema_name,
            "name": name,
            "object_type": object_type,
            "comment": comment,
            "columns": sorted(column_hashes),
            "constraints": sorted(constraint_hashes),
            "indexes": sorted(index_hashes),
        }
    )
