"""Native MongoDB read-only schema introspection connector (requires ``rad-sdb[mongodb]``).

Uses ``pymongo`` directly (NOT SQLAlchemy). Discovers databases, collections, indexes,
and nested JSON/document fields using bounded read-only sampling. Never creates, modifies,
or deletes anything inside the connected MongoDB deployment.
"""

from __future__ import annotations

import datetime
from typing import Any

from rad_sdb.core.db_providers import (
    build_mongo_client_args,
    mask_connection_url,
)
from rad_sdb.core.errors import ConnectorError
from rad_sdb.core.secrets import SecretResolver

from .base import (
    ConnectionTestResult,
    ConnectorCapabilities,
    LiveSchemaFingerprint,
    RawColumn,
    RawIndex,
    RawSchemaObject,
    SourceConnectionSpec,
)
from .common import hash_fingerprint_rows, is_internal_metadata_object

_SYSTEM_DBS = frozenset({"admin", "local", "config"})
_DEFAULT_SAMPLE_SIZE = 100
_MAX_SAMPLE_SIZE = 1000
_MAX_DEPTH = 4
_MAX_FIELDS = 250


def _infer_bson_type(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, int):
        return "int"
    if isinstance(val, float):
        return "double"
    if isinstance(val, str):
        return "string"
    if isinstance(val, (datetime.datetime, datetime.date)):
        return "date"
    if isinstance(val, (bytes, bytearray)):
        return "binary"
    if isinstance(val, dict):
        return "object"
    if isinstance(val, list):
        return "array"
    cls_name = type(val).__name__.lower()
    if cls_name == "objectid":
        return "objectId"
    if cls_name == "decimal128":
        return "decimal"
    if cls_name == "regex":
        return "regex"
    return cls_name or "mixed"


def _flatten_document_types(
    doc: dict[str, Any],
    field_types: dict[str, set[str]],
    field_present: dict[str, int],
    *,
    prefix: str = "",
    depth: int = 0,
) -> None:
    if depth > _MAX_DEPTH or len(field_types) >= _MAX_FIELDS:
        return
    for key, val in doc.items():
        if not isinstance(key, str):
            continue
        path = f"{prefix}.{key}" if prefix else key
        if path not in field_types and len(field_types) >= _MAX_FIELDS:
            return
        tname = _infer_bson_type(val)
        field_types.setdefault(path, set()).add(tname)
        field_present[path] = field_present.get(path, 0) + 1
        if isinstance(val, dict) and depth < _MAX_DEPTH:
            _flatten_document_types(val, field_types, field_present, prefix=path, depth=depth + 1)
        elif isinstance(val, list) and depth < _MAX_DEPTH:
            for item in val[:5]:
                if isinstance(item, dict):
                    _flatten_document_types(
                        item,
                        field_types,
                        field_present,
                        prefix=f"{path}[]",
                        depth=depth + 1,
                    )


def classify_mongo_error(exc: Exception) -> str:
    """Return a clear, credential-masked MongoDB error description."""
    raw = mask_connection_url(str(exc))
    low = raw.lower()
    if "authentication failed" in low or "auth failed" in low or "code\": 18" in low or "code=18" in low:
        return f"Invalid MongoDB credentials or authSource: {raw}"
    if "not authorized" in low or "unauthorized" in low or "code\": 13" in low:
        return f"Insufficient MongoDB read permissions: {raw}"
    if "timed out" in low or "timeout" in low:
        return f"MongoDB connection timeout: {raw}"
    if "ssl" in low or "tls" in low or "certificate" in low:
        return f"MongoDB TLS/SSL configuration error: {raw}"
    if "connection refused" in low or "name or service not known" in low or "getaddrinfo" in low:
        return f"MongoDB host unreachable or port unavailable: {raw}"
    return f"MongoDB connection failed: {raw}"


class MongoDBConnector:
    """Introspects MongoDB deployments natively via ``pymongo`` in read-only mode."""

    provider = "mongodb"

    def __init__(self, spec: SourceConnectionSpec, secret_resolver: SecretResolver) -> None:
        self._spec = spec
        self._resolver = secret_resolver
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import pymongo
        except ImportError as exc:
            raise ConnectorError(
                'MongoDB driver not installed. Install with: pip install "rad-sdb[mongodb]"'
            ) from exc
        password = self._resolver.resolve(self._spec.secret_ref)
        uri, kwargs = build_mongo_client_args(
            host=self._spec.host,
            port=self._spec.port,
            username=self._spec.username,
            password=password,
            extra_options=self._spec.extra_options,
        )
        self._client = pymongo.MongoClient(uri, **kwargs)
        return self._client

    def _sample_size(self) -> int:
        raw = self._spec.extra_options.get("sample_size")
        try:
            n = int(raw) if raw is not None else _DEFAULT_SAMPLE_SIZE
        except (TypeError, ValueError):
            n = _DEFAULT_SAMPLE_SIZE
        return max(1, min(n, _MAX_SAMPLE_SIZE))

    def capabilities(self) -> ConnectorCapabilities:
        ver = None
        if self._client is not None:
            try:
                ver = str(self._client.server_info().get("version") or "")
            except Exception:
                ver = None
        return ConnectorCapabilities(
            provider=self.provider,
            schemas=True,
            views=False,
            materialized_views=False,
            check_constraints=False,
            comments=True,
            partial_indexes=False,
            enum_values=False,
            foreign_keys=False,
            indexes=True,
            read_only_session_enforced=False,
            server_version=ver,
        )

    def test_connection(self) -> ConnectionTestResult:
        try:
            client = self._get_client()
            client.admin.command("ping")
            ver = str(client.server_info().get("version") or "")
            db_name = (self._spec.database_name or "").strip()
            col_count = 0
            if db_name:
                cols = client[db_name].list_collection_names()
                col_count = len([c for c in cols if not c.startswith("system.")])
            return ConnectionTestResult(
                ok=True,
                provider=self.provider,
                server_version=ver or None,
                read_only_verified=False,
                message=(
                    f"Connected to MongoDB {ver} (found {col_count} collections in '{db_name}'). "
                    "AI queries run strictly through the read-only MongoDB guard."
                    if db_name
                    else f"Connected to MongoDB {ver}. AI queries run strictly through the read-only MongoDB guard."
                ),
            )
        except ConnectorError:
            raise
        except Exception as exc:
            return ConnectionTestResult(
                ok=False,
                provider=self.provider,
                read_only_verified=False,
                message=classify_mongo_error(exc),
            )

    def compute_live_fingerprint(self) -> LiveSchemaFingerprint:
        client = self._get_client()
        rows: list[tuple[Any, ...]] = []
        col_total = 0
        for db_name in self.list_schemas():
            db = client[db_name]
            for coll_name in sorted(db.list_collection_names()):
                if coll_name.startswith("system.") or is_internal_metadata_object(coll_name, db_name):
                    continue
                col_total += 1
                try:
                    idx_names = sorted(db[coll_name].index_information().keys())
                except Exception:
                    idx_names = []
                rows.append((db_name, coll_name, ",".join(idx_names)))
        return LiveSchemaFingerprint(
            fingerprint_hash=hash_fingerprint_rows(rows),
            object_count=col_total,
            column_count=col_total,
        )

    def list_schemas(self) -> list[str]:
        if self._spec.include_schemas:
            return sorted(s for s in self._spec.include_schemas if s not in self._spec.exclude_schemas)
        db_name = (self._spec.database_name or "").strip()
        if db_name and db_name not in _SYSTEM_DBS:
            return [db_name]
        client = self._get_client()
        try:
            dbs = sorted(client.list_database_names())
        except Exception:
            return [db_name] if db_name else []
        return [
            d for d in dbs if d not in _SYSTEM_DBS and d not in self._spec.exclude_schemas
        ]

    def discover_objects(self, schema_name: str) -> list[tuple[str, str]]:
        client = self._get_client()
        db = client[schema_name]
        items: list[tuple[str, str]] = []
        for coll_name in sorted(db.list_collection_names()):
            if coll_name.startswith("system.") or is_internal_metadata_object(coll_name, schema_name):
                continue
            items.append((coll_name, "table"))
        return items

    def introspect_object(
        self, schema_name: str, object_name: str, object_type: str
    ) -> RawSchemaObject:
        client = self._get_client()
        coll = client[schema_name][object_name]
        sample_limit = self._sample_size()
        field_types: dict[str, set[str]] = {}
        field_present: dict[str, int] = {}
        sampled = 0
        for doc in coll.find({}).limit(sample_limit):
            if isinstance(doc, dict):
                sampled += 1
                _flatten_document_types(doc, field_types, field_present)

        columns: list[RawColumn] = []
        for pos, path in enumerate(sorted(field_types.keys()), start=1):
            types = sorted(field_types[path])
            dtype = " | ".join(types) if types else "mixed"
            columns.append(
                RawColumn(
                    name=path,
                    ordinal_position=pos,
                    data_type=dtype,
                    nullable=field_present.get(path, 0) < sampled or "null" in field_types[path],
                    is_primary_key=(path == "_id"),
                )
            )

        indexes: list[RawIndex] = []
        try:
            for idx_name, idx_info in sorted(coll.index_information().items()):
                keys = tuple(str(k[0]) for k in (idx_info.get("key") or []))
                indexes.append(
                    RawIndex(
                        name=str(idx_name),
                        columns=keys,
                        unique=bool(idx_info.get("unique", False)),
                    )
                )
        except Exception:
            pass

        return RawSchemaObject(
            schema_name=schema_name,
            name=object_name,
            object_type=object_type,
            comment=f"MongoDB collection (schema inferred from {sampled} sampled documents)",
            columns=tuple(columns),
            indexes=tuple(indexes),
        )

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None
