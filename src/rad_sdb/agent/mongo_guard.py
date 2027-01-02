"""Strict read-only MongoDB query validator & executor.

Never executes SQLGlot against MongoDB and never allows write, DDL, or admin operations.
Approved read-only operations:
  - ``find``
  - ``count_documents``
  - ``distinct``
  - ``aggregate`` (blocks ``$out``, ``$merge``, ``$where``, ``$function``, ``$accumulator``)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from rad_sdb.core.config import get_settings
from rad_sdb.core.db_providers import build_mongo_client_args
from rad_sdb.core.errors import ReadOnlyViolationError
from rad_sdb.core.secrets import DefaultSecretResolver
from rad_sdb.intelligence.policy import ProjectSQLPolicy
from rad_sdb.metadata.models import CatalogSnapshot, DataSource

_ALLOWED_OPERATIONS = frozenset({"find", "count_documents", "distinct", "aggregate"})
_FORBIDDEN_OPS = frozenset(
    {
        "$where",
        "$function",
        "$accumulator",
        "$out",
        "$merge",
        "$eval",
    }
)
_FORBIDDEN_STAGES = frozenset({"$out", "$merge", "$collstats", "$currentop", "$listlocalSessions"})


class MongoValidationResult(BaseModel, frozen=True):
    valid: bool
    normalized_query: dict[str, Any] = Field(default_factory=dict)
    collection: str = ""
    operation: str = ""
    reasons: tuple[str, ...] = ()


def _scan_forbidden_operators(node: Any) -> str | None:
    if isinstance(node, dict):
        for k, v in node.items():
            kl = str(k).lower()
            if kl in _FORBIDDEN_OPS:
                return f"Forbidden MongoDB operator detected: '{k}'."
            err = _scan_forbidden_operators(v)
            if err is not None:
                return err
    elif isinstance(node, list):
        for item in node:
            err = _scan_forbidden_operators(item)
            if err is not None:
                return err
    return None


def validate_read_only_mongo_query(
    query: str | dict[str, Any],
    snapshot: CatalogSnapshot,
    *,
    max_rows: int = 200,
    sql_policy: ProjectSQLPolicy | None = None,
) -> MongoValidationResult:
    """Validate a JSON MongoDB read-only query against a pinned ``CatalogSnapshot``."""
    if isinstance(query, str):
        try:
            payload = json.loads(query)
        except json.JSONDecodeError as exc:
            return MongoValidationResult(valid=False, reasons=(f"Invalid MongoDB JSON query: {exc}",))
    else:
        payload = query

    if not isinstance(payload, dict):
        return MongoValidationResult(valid=False, reasons=("MongoDB query must be a JSON object.",))

    collection = str(payload.get("collection") or "").strip()
    operation = str(payload.get("operation") or "").strip().lower()
    if not collection:
        return MongoValidationResult(valid=False, reasons=("MongoDB query requires 'collection'.",))
    if operation not in _ALLOWED_OPERATIONS:
        return MongoValidationResult(
            valid=False,
            reasons=(
                f"Forbidden MongoDB operation '{operation}'. "
                f"Allowed read-only operations: {', '.join(sorted(_ALLOWED_OPERATIONS))}.",
            ),
        )
    if collection.startswith("system.") or collection.startswith("_udb_"):
        return MongoValidationResult(
            valid=False,
            reasons=(f"Access to internal collection '{collection}' is forbidden.",),
        )

    known_collections = {obj.name.lower(): obj for obj in snapshot.objects}
    if collection.lower() not in known_collections:
        return MongoValidationResult(
            valid=False,
            reasons=(f"Collection '{collection}' does not exist in pinned snapshot {snapshot.id}.",),
        )
    obj = known_collections[collection.lower()]

    if sql_policy is not None:
        if not sql_policy.allowed_tables:
            return MongoValidationResult(
                valid=False,
                reasons=("Project policy denies all collections (allowlist is empty).",),
            )
        if not sql_policy.is_table_allowed(obj.name, obj.schema_name):
            return MongoValidationResult(
                valid=False,
                reasons=(f"Collection '{obj.name}' is not permitted by project policy.",),
            )

    err = _scan_forbidden_operators(payload)
    if err is not None:
        return MongoValidationResult(valid=False, reasons=(err,))

    if operation == "aggregate":
        pipeline = payload.get("pipeline")
        if not isinstance(pipeline, list):
            return MongoValidationResult(
                valid=False,
                reasons=("MongoDB 'aggregate' requires a list 'pipeline'.",),
            )
        for stage in pipeline:
            if not isinstance(stage, dict):
                return MongoValidationResult(valid=False, reasons=("Each aggregation stage must be an object.",))
            for k in stage:
                if str(k).lower() in _FORBIDDEN_STAGES:
                    return MongoValidationResult(
                        valid=False,
                        reasons=(f"Forbidden aggregation stage '{k}' in read-only mode.",),
                    )
    elif operation == "distinct" and not str(payload.get("field") or "").strip():
        return MongoValidationResult(
            valid=False,
            reasons=("MongoDB 'distinct' requires 'field'.",),
        )

    normalized = dict(payload)
    normalized["collection"] = obj.name
    normalized["operation"] = operation
    req_limit = normalized.get("limit")
    if req_limit is None:
        normalized["limit"] = max_rows
    else:
        try:
            normalized["limit"] = max(1, min(int(req_limit), max_rows))
        except (TypeError, ValueError):
            normalized["limit"] = max_rows

    if sql_policy is not None:
        blocked = sql_policy.blocked_columns_for(obj.name, obj.schema_name)
        if blocked and operation == "find":
            proj = dict(normalized.get("projection") or {})
            for bcol in blocked:
                proj[bcol] = 0
            normalized["projection"] = proj
        elif blocked and operation == "distinct":
            field = str(normalized.get("field") or "").lower()
            if field in blocked:
                return MongoValidationResult(
                    valid=False,
                    reasons=(f"Field '{field}' is blocked by project policy.",),
                )

    return MongoValidationResult(
        valid=True,
        normalized_query=normalized,
        collection=obj.name,
        operation=operation,
    )


def _json_safe(val: Any) -> Any:
    if isinstance(val, dict):
        return {str(k): _json_safe(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_json_safe(x) for x in val]
    if isinstance(val, (str, int, float, bool)) or val is None:
        return val
    return str(val)


def execute_read_only_mongo_query(
    source: DataSource,
    query: dict[str, Any],
    *,
    max_rows: int = 200,
    timeout_seconds: float = 15.0,
    allowed_file_dir: str | Path | None = None,
    secret_vault: object | None = None,
) -> tuple[tuple[str, ...], tuple[dict[str, Any], ...]]:
    """Execute a pre-validated read-only MongoDB operation with ``maxTimeMS`` & row cap."""
    try:
        import pymongo
    except ImportError as exc:
        raise ReadOnlyViolationError(
            'MongoDB driver not installed. Install with: pip install "rad-sdb[mongodb]"'
        ) from exc

    operation = str(query.get("operation") or "").lower()
    collection = str(query.get("collection") or "")
    if operation not in _ALLOWED_OPERATIONS or not collection:
        raise ReadOnlyViolationError(f"Unsupported or disallowed MongoDB operation '{operation}'.")

    err = _scan_forbidden_operators(query)
    if err is not None:
        raise ReadOnlyViolationError(err)

    base_dir = allowed_file_dir if allowed_file_dir is not None else get_settings().secret_files_dir
    resolver = DefaultSecretResolver(allowed_file_dir=base_dir, vault=secret_vault)
    password = resolver.resolve(source.secret_ref)
    uri, kwargs = build_mongo_client_args(
        host=source.host,
        port=source.port,
        username=source.username,
        password=password,
        extra_options=dict(source.extra_options or {}),
    )
    timeout_ms = max(1000, min(int(timeout_seconds * 1000), 120_000))
    kwargs["socketTimeoutMS"] = timeout_ms

    limit = max(1, min(int(query.get("limit") or max_rows), max_rows))
    client = pymongo.MongoClient(uri, **kwargs)
    try:
        coll = client[source.database_name][collection]
        flt = query.get("filter") if isinstance(query.get("filter"), dict) else {}
        if operation == "count_documents":
            cnt = coll.count_documents(flt, maxTimeMS=timeout_ms)
            return ("count",), ({"count": int(cnt)},)
        if operation == "distinct":
            field = str(query.get("field") or "")
            vals = coll.distinct(field, filter=flt, maxTimeMS=timeout_ms)[:limit]
            return (field,), tuple({field: _json_safe(v)} for v in vals)
        if operation == "aggregate":
            pipeline = list(query.get("pipeline") or [])
            for stage in pipeline:
                if isinstance(stage, dict) and any(str(k).lower() in _FORBIDDEN_STAGES for k in stage):
                    raise ReadOnlyViolationError("Forbidden aggregation stage in read-only mode.")
            pipeline.append({"$limit": limit})
            docs = [_json_safe(d) for d in coll.aggregate(pipeline, maxTimeMS=timeout_ms)]
        else:
            proj = query.get("projection") if isinstance(query.get("projection"), dict) else None
            cur = coll.find(flt, proj, max_time_ms=timeout_ms)
            if isinstance(query.get("sort"), list):
                cur = cur.sort(query["sort"])
            docs = [_json_safe(d) for d in cur.limit(limit)]

        cols_set: list[str] = []
        seen: set[str] = set()
        for d in docs:
            if isinstance(d, dict):
                for k in d:
                    if k not in seen:
                        seen.add(k)
                        cols_set.append(k)
        if not cols_set:
            return (), ()
        rows = tuple({c: (d.get(c) if isinstance(d, dict) else None) for c in cols_set} for d in docs)
        return tuple(cols_set), rows
    finally:
        client.close()
