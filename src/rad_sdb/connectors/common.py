"""Shared SQLAlchemy 2.x Inspector helper with read-only session enforcement."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from sqlalchemy import Engine, inspect, text

from .base import RawColumn, RawConstraint, RawIndex, RawSchemaObject

INTERNAL_METADATA_PREFIX = "_udb_"
INTERNAL_METADATA_SCHEMA_PG = "udb_meta"

_ENUM_RE = re.compile(r"'((?:[^'\\]|\\.)*)'")


def is_internal_metadata_object(name: str, schema_name: str | None = None) -> bool:
    """Return True if an object belongs to UDIP's own co-located metadata namespace."""
    return name.lower().startswith(INTERNAL_METADATA_PREFIX) or bool(
        schema_name and schema_name.lower() == INTERNAL_METADATA_SCHEMA_PG
    )


def hash_fingerprint_rows(rows: list[tuple[Any, ...]]) -> str:
    """Compute a deterministic SHA-256 hash over lightweight catalog fingerprint rows."""
    h = hashlib.sha256()
    for row in rows:
        line = "\x1f".join("" if v is None else str(v) for v in row) + "\n"
        h.update(line.encode("utf-8"))
    return h.hexdigest()


def extract_enum_values(col_type_obj: Any, type_str: str) -> tuple[str, ...]:
    """Extract ENUM literal values when exposed by SQLAlchemy or MySQL type string."""
    enums = getattr(col_type_obj, "enums", None)
    if enums:
        return tuple(str(v) for v in enums)
    if type_str.upper().startswith("ENUM("):
        return tuple(_ENUM_RE.findall(type_str))
    return ()


def introspect_with_inspector(
    engine: Engine,
    schema_name: str,
    object_name: str,
    object_type: str,
    *,
    inspect_schema_arg: str | None,
    support_check_constraints: bool = False,
    support_comments: bool = False,
) -> RawSchemaObject:
    """Introspect a single table, view, or materialized view deterministically."""
    inspector = inspect(engine)

    raw_cols = inspector.get_columns(object_name, schema=inspect_schema_arg)
    pk_info = inspector.get_pk_constraint(object_name, schema=inspect_schema_arg) or {}
    pk_cols = list(pk_info.get("constrained_columns") or [])
    pk_set = set(pk_cols)

    columns: list[RawColumn] = []
    for idx, col in enumerate(raw_cols, start=1):
        col_type_obj = col["type"]
        type_str = str(col_type_obj)
        default_raw = col.get("default")
        columns.append(
            RawColumn(
                name=str(col["name"]),
                ordinal_position=idx,
                data_type=type_str,
                nullable=bool(col.get("nullable", True)),
                default_expr=str(default_raw) if default_raw is not None else None,
                is_primary_key=str(col["name"]) in pk_set,
                comment=col.get("comment") if support_comments else None,
                enum_values=extract_enum_values(col_type_obj, type_str),
            )
        )

    constraints: list[RawConstraint] = []
    if pk_cols:
        constraints.append(
            RawConstraint(
                name=pk_info.get("name"),
                constraint_type="primary_key",
                columns=tuple(pk_cols),
            )
        )

    if object_type == "table":
        try:
            for fk in inspector.get_foreign_keys(object_name, schema=inspect_schema_arg):
                constraints.append(
                    RawConstraint(
                        name=fk.get("name"),
                        constraint_type="foreign_key",
                        columns=tuple(fk.get("constrained_columns") or ()),
                        referred_schema=fk.get("referred_schema") or schema_name,
                        referred_table=fk.get("referred_table"),
                        referred_columns=tuple(fk.get("referred_columns") or ()),
                    )
                )
        except NotImplementedError:
            pass

        try:
            for uq in inspector.get_unique_constraints(object_name, schema=inspect_schema_arg):
                constraints.append(
                    RawConstraint(
                        name=uq.get("name"),
                        constraint_type="unique",
                        columns=tuple(uq.get("column_names") or ()),
                    )
                )
        except NotImplementedError:
            pass

        if support_check_constraints:
            try:
                for chk in inspector.get_check_constraints(object_name, schema=inspect_schema_arg):
                    constraints.append(
                        RawConstraint(
                            name=chk.get("name"),
                            constraint_type="check",
                            check_expr=chk.get("sqltext"),
                        )
                    )
            except NotImplementedError:
                pass

    indexes: list[RawIndex] = []
    if object_type == "table":
        try:
            for ix in inspector.get_indexes(object_name, schema=inspect_schema_arg):
                opts = ix.get("dialect_options") or {}
                where_expr = (
                    opts.get("postgresql_where")
                    or opts.get("sqlite_where")
                    or None
                )
                indexes.append(
                    RawIndex(
                        name=str(ix.get("name") or "unnamed"),
                        columns=tuple(str(c) for c in (ix.get("column_names") or []) if c is not None),
                        unique=bool(ix.get("unique", False)),
                        where_expr=str(where_expr) if where_expr else None,
                    )
                )
        except NotImplementedError:
            pass

    table_comment: str | None = None
    if support_comments:
        try:
            comment_info = inspector.get_table_comment(object_name, schema=inspect_schema_arg)
            if isinstance(comment_info, dict):
                table_comment = comment_info.get("text")
        except NotImplementedError:
            pass

    return RawSchemaObject(
        schema_name=schema_name,
        name=object_name,
        object_type=object_type,
        comment=table_comment,
        columns=tuple(columns),
        constraints=tuple(
            sorted(
                constraints,
                key=lambda c: (c.constraint_type, c.name or "", c.columns),
            )
        ),
        indexes=tuple(sorted(indexes, key=lambda i: (i.name, i.columns))),
    )


def fetch_scalar_version(engine: Engine, sql: str) -> str | None:
    try:
        with engine.connect() as conn:
            val = conn.execute(text(sql)).scalar()
            return str(val) if val is not None else None
    except Exception:
        return None
