"""Minimal pointer-only JSON connection registry (no catalog metadata, no passwords)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from rad_sdb.core.errors import ConflictError, NotFoundError
from rad_sdb.metadata.models import DataSource

_POINTER_FIELDS = (
    "id",
    "workspace_id",
    "name",
    "provider",
    "host",
    "port",
    "database_name",
    "username",
    "secret_ref",
    "include_schemas",
    "exclude_schemas",
    "extra_options",
)


class ConnectionRegistry:
    """Persists ONLY minimal connection pointers + SecretRef URIs to JSON.

    NO metadata convention data (no active_snapshot_id, no read_only_verified,
    no schemas, tables, columns, snapshots, diffs, reference models, mappings,
    evidence, or review decisions) and NO plaintext passwords are ever saved
    locally. Everything lives inside each connected database's ``_udb_*`` tables
    (or ``udb_meta`` schema on PostgreSQL).
    """

    def __init__(self, path: str | Path = ".udb/connections.json") -> None:
        self._path = Path(path)
        self._lock = threading.Lock()

    def _read_all(self) -> list[DataSource]:
        if not self._path.is_file():
            return []
        raw = json.loads(self._path.read_text(encoding="utf-8") or "[]")
        return [DataSource.model_validate(item) for item in raw]

    def _write_all(self, sources: list[DataSource]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        payload = [
            {k: v for k, v in s.model_dump(mode="json").items() if k in _POINTER_FIELDS}
            for s in sources
        ]
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

    def list_by_workspace(self, workspace_id: str) -> list[DataSource]:
        with self._lock:
            return sorted(
                (s for s in self._read_all() if s.workspace_id == workspace_id),
                key=lambda s: s.name.lower(),
            )

    def list_all(self) -> list[DataSource]:
        with self._lock:
            return self._read_all()

    def get(self, workspace_id: str, source_id: str) -> DataSource | None:
        with self._lock:
            for s in self._read_all():
                if s.workspace_id == workspace_id and s.id == source_id:
                    return s
            return None

    def create(self, source: DataSource) -> DataSource:
        with self._lock:
            items = self._read_all()
            if any(
                s.workspace_id == source.workspace_id and s.name == source.name for s in items
            ):
                raise ConflictError(
                    f"Data source '{source.name}' already exists in workspace.",
                    details={"workspace_id": source.workspace_id, "name": source.name},
                )
            items.append(source)
            self._write_all(items)
            return source

    def update(self, source: DataSource) -> DataSource:
        with self._lock:
            items = self._read_all()
            for i, s in enumerate(items):
                if s.workspace_id == source.workspace_id and s.id == source.id:
                    items[i] = source
                    self._write_all(items)
                    return source
            raise NotFoundError("Data source not found.", details={"source_id": source.id})

    def delete(self, workspace_id: str, source_id: str) -> bool:
        with self._lock:
            items = self._read_all()
            kept = [s for s in items if not (s.workspace_id == workspace_id and s.id == source_id)]
            if len(kept) == len(items):
                return False
            self._write_all(kept)
            return True
