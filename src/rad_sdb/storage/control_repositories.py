"""Repositories for the central RAD-SDB multi-project control plane."""

from __future__ import annotations

import threading
from builtins import list as builtins_list
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import CursorResult, delete, desc, func, select, update

from rad_sdb.core.errors import ConflictError, NotFoundError, ValidationError
from rad_sdb.core.ids import new_id

from .control_db import ControlDatabase
from .control_models import (
    ProjectAIConfigRow,
    ProjectAPIKeyRow,
    ProjectAuditLogRow,
    ProjectChatMessageRow,
    ProjectRequestLogRow,
    ProjectRow,
    ProjectSessionMappingRow,
    ProjectTablePermissionRow,
    ProjectUserPolicyRow,
)

VALID_PROJECT_STATUSES = frozenset(
    {"draft", "active", "paused", "archived", "deletion_pending", "deleted"}
)
VALID_TRUST_MODES = frozenset({"shared_project", "signed_hmac"})


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _project_to_dict(row: ProjectRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "name": row.name,
        "description": row.description,
        "external_ref": row.external_ref,
        "workspace_id": row.workspace_id,
        "source_id": row.source_id,
        "active_snapshot_id": row.active_snapshot_id,
        "inherit_global_ai": bool(row.inherit_global_ai),
        "ai_config_id": row.ai_config_id,
        "trust_mode": row.trust_mode,
        "has_user_signing_secret": bool(row.user_signing_secret_vault_key),
        "max_rows": row.max_rows,
        "rate_limit_rpm": row.rate_limit_rpm,
        "expose_response": bool(getattr(row, "expose_response", True)),
        "expose_sql": bool(row.expose_sql),
        "expose_tables": bool(getattr(row, "expose_tables", False)),
        "expose_structure": bool(getattr(row, "expose_structure", False)),
        "expose_trace": bool(getattr(row, "expose_trace", False)),
        "allow_system_catalogs": bool(row.allow_system_catalogs),
        "chat_retention_days": int(getattr(row, "chat_retention_days", 0) or 0),
        "status": row.status,
        "policy_version": row.policy_version,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "archived_at": row.archived_at.isoformat() if row.archived_at else None,
    }


def _api_key_to_dict(row: ProjectAPIKeyRow) -> dict[str, Any]:
    now = _utcnow()
    exp = _as_utc(row.expires_at)
    if row.revoked_at is not None:
        status = "revoked"
    elif exp is not None and exp <= now:
        status = "expired"
    else:
        status = "active"
    return {
        "id": row.id,
        "project_id": row.project_id,
        "name": row.name,
        "key_prefix": row.key_prefix,
        "scopes": list(row.scopes_json or []),
        "rate_limit_rpm": row.rate_limit_rpm,
        "status": status,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "created_by": row.created_by,
    }


class ProjectRepository:
    def __init__(self, db: ControlDatabase) -> None:
        self._db = db

    def create(
        self,
        *,
        workspace_id: str,
        name: str,
        description: str = "",
        external_ref: str | None = None,
        tenant_id: str | None = None,
        source_id: str | None = None,
        active_snapshot_id: str | None = None,
        inherit_global_ai: bool = True,
        trust_mode: str = "shared_project",
        max_rows: int = 200,
        rate_limit_rpm: int = 60,
        expose_response: bool = True,
        expose_sql: bool = False,
        expose_tables: bool = False,
        expose_structure: bool = False,
        expose_trace: bool = False,
        allow_system_catalogs: bool = False,
        chat_retention_days: int = 0,
        status: str = "draft",
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValidationError("Project name is required.")
        if status not in VALID_PROJECT_STATUSES:
            raise ValidationError(f"Invalid project status '{status}'.")
        if trust_mode not in VALID_TRUST_MODES:
            raise ValidationError(f"Invalid trust_mode '{trust_mode}'.")
        now = _utcnow()
        row = ProjectRow(
            id=new_id("proj"),
            tenant_id=(tenant_id or None),
            name=clean_name,
            description=description.strip(),
            external_ref=(external_ref.strip() if external_ref else None),
            workspace_id=workspace_id,
            source_id=(source_id or None),
            active_snapshot_id=(active_snapshot_id or None),
            inherit_global_ai=inherit_global_ai,
            trust_mode=trust_mode,
            max_rows=max(1, min(int(max_rows), 500)),
            rate_limit_rpm=max(1, min(int(rate_limit_rpm), 10000)),
            expose_response=bool(expose_response),
            expose_sql=bool(expose_sql),
            expose_tables=bool(expose_tables),
            expose_structure=bool(expose_structure),
            expose_trace=bool(expose_trace),
            allow_system_catalogs=bool(allow_system_catalogs),
            chat_retention_days=max(0, min(int(chat_retention_days or 0), 3650)),
            status=status,
            policy_version=1,
            created_at=now,
            updated_at=now,
        )
        with self._db.session() as sess:
            sess.add(row)
            sess.flush()
            return _project_to_dict(row)

    def get(
        self, project_id: str, *, workspace_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._db.session() as sess:
            stmt = select(ProjectRow).where(ProjectRow.id == project_id)
            if workspace_id is not None:
                stmt = stmt.where(ProjectRow.workspace_id == workspace_id)
            row = sess.scalar(stmt)
            return _project_to_dict(row) if row is not None else None

    def get_row(
        self, project_id: str, *, workspace_id: str | None = None
    ) -> ProjectRow | None:
        with self._db.session() as sess:
            stmt = select(ProjectRow).where(ProjectRow.id == project_id)
            if workspace_id is not None:
                stmt = stmt.where(ProjectRow.workspace_id == workspace_id)
            return sess.scalar(stmt)

    def list(
        self,
        *,
        workspace_id: str,
        status: str | None = None,
        source_id: str | None = None,
        search: str | None = None,
        include_archived: bool = False,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        with self._db.session() as sess:
            stmt = select(ProjectRow).where(ProjectRow.workspace_id == workspace_id)
            if status:
                stmt = stmt.where(ProjectRow.status == status)
            else:
                excluded: list[str] = []
                if not include_deleted:
                    excluded.append("deleted")
                if not include_archived:
                    excluded.append("archived")
                if excluded:
                    stmt = stmt.where(ProjectRow.status.not_in(excluded))
            if source_id:
                stmt = stmt.where(ProjectRow.source_id == source_id)
            rows = list(sess.scalars(stmt.order_by(desc(ProjectRow.created_at))))
            if search:
                needle = search.strip().lower()
                rows = [
                    r
                    for r in rows
                    if needle in r.name.lower()
                    or needle in r.id.lower()
                    or (r.external_ref and needle in r.external_ref.lower())
                ]
            return [_project_to_dict(r) for r in rows]

    def count_referencing_source(
        self, workspace_id: str, source_id: str
    ) -> builtins_list[dict[str, Any]]:
        """Return non-deleted projects currently referencing ``source_id``."""
        with self._db.session() as sess:
            rows = list(
                sess.scalars(
                    select(ProjectRow).where(
                        ProjectRow.workspace_id == workspace_id,
                        ProjectRow.source_id == source_id,
                        ProjectRow.status != "deleted",
                    )
                )
            )
            return [_project_to_dict(r) for r in rows]

    def update(
        self, project_id: str, *, workspace_id: str, **fields: Any
    ) -> dict[str, Any]:
        allowed = {
            "name",
            "description",
            "external_ref",
            "tenant_id",
            "source_id",
            "active_snapshot_id",
            "inherit_global_ai",
            "ai_config_id",
            "trust_mode",
            "user_signing_secret_vault_key",
            "max_rows",
            "rate_limit_rpm",
            "expose_response",
            "expose_sql",
            "expose_tables",
            "expose_structure",
            "expose_trace",
            "allow_system_catalogs",
            "chat_retention_days",
            "status",
            "archived_at",
            "bump_policy_version",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValidationError(f"Unsupported project fields: {sorted(unknown)}")
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectRow).where(
                    ProjectRow.id == project_id,
                    ProjectRow.workspace_id == workspace_id,
                )
            )
            if row is None:
                raise NotFoundError(
                    "Project not found.", details={"project_id": project_id}
                )
            bump = bool(fields.pop("bump_policy_version", False))
            for k, v in fields.items():
                if k == "status" and v not in VALID_PROJECT_STATUSES:
                    raise ValidationError(f"Invalid project status '{v}'.")
                if k == "trust_mode" and v not in VALID_TRUST_MODES:
                    raise ValidationError(f"Invalid trust_mode '{v}'.")
                if k == "name":
                    clean = str(v).strip()
                    if not clean:
                        raise ValidationError("Project name must not be empty.")
                    v = clean
                if k == "max_rows":
                    v = max(1, min(int(v), 500))
                if k == "rate_limit_rpm":
                    v = max(1, min(int(v), 10000))
                if k == "chat_retention_days":
                    v = max(0, min(int(v or 0), 3650))
                setattr(row, k, v)
            if bump:
                row.policy_version += 1
            row.updated_at = _utcnow()
            sess.flush()
            return _project_to_dict(row)

    def permanent_delete(self, project_id: str, *, workspace_id: str) -> bool:
        """Delete a project and all RAD-owned child rows (never touches external DB)."""
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectRow).where(
                    ProjectRow.id == project_id,
                    ProjectRow.workspace_id == workspace_id,
                )
            )
            if row is None:
                return False
            sess.delete(row)
            return True


class ProjectPermissionRepository:
    def __init__(self, db: ControlDatabase) -> None:
        self._db = db

    def list_for_project(self, project_id: str) -> list[dict[str, Any]]:
        with self._db.session() as sess:
            rows = list(
                sess.scalars(
                    select(ProjectTablePermissionRow)
                    .where(ProjectTablePermissionRow.project_id == project_id)
                    .order_by(
                        ProjectTablePermissionRow.schema_name,
                        ProjectTablePermissionRow.table_name,
                    )
                )
            )
            return [
                {
                    "id": r.id,
                    "project_id": r.project_id,
                    "schema_name": r.schema_name,
                    "table_name": r.table_name,
                    "is_allowed": bool(r.is_allowed),
                    "blocked_columns": list(r.blocked_columns_json or []),
                    "approved_by": r.approved_by,
                    "approved_at": r.approved_at.isoformat() if r.approved_at else None,
                }
                for r in rows
            ]

    def replace_permissions(
        self,
        project_id: str,
        entries: list[dict[str, Any]],
        *,
        approved_by: str = "admin",
    ) -> list[dict[str, Any]]:
        now = _utcnow()
        with self._db.session() as sess:
            sess.execute(
                delete(ProjectTablePermissionRow).where(
                    ProjectTablePermissionRow.project_id == project_id
                )
            )
            for item in entries:
                tname = str(item.get("table_name") or "").strip()
                if not tname:
                    continue
                sname = str(item.get("schema_name") or "").strip()
                blocked = sorted(
                    {
                        str(c).strip().lower()
                        for c in (item.get("blocked_columns") or [])
                        if str(c).strip()
                    }
                )
                is_allowed = bool(item.get("is_allowed", False))
                sess.add(
                    ProjectTablePermissionRow(
                        id=new_id("ptp"),
                        project_id=project_id,
                        schema_name=sname,
                        table_name=tname,
                        is_allowed=is_allowed,
                        blocked_columns_json=blocked,
                        approved_by=approved_by if is_allowed else None,
                        approved_at=now if is_allowed else None,
                    )
                )
            # Bump policy version to invalidate caches immediately
            sess.execute(
                update(ProjectRow)
                .where(ProjectRow.id == project_id)
                .values(policy_version=ProjectRow.policy_version + 1, updated_at=now)
            )
        return self.list_for_project(project_id)

    def list_role_policies(self, project_id: str) -> list[dict[str, Any]]:
        with self._db.session() as sess:
            rows = list(
                sess.scalars(
                    select(ProjectUserPolicyRow)
                    .where(ProjectUserPolicyRow.project_id == project_id)
                    .order_by(ProjectUserPolicyRow.external_role)
                )
            )
            return [
                {
                    "id": r.id,
                    "project_id": r.project_id,
                    "external_role": r.external_role,
                    "allowed_tables": list(r.allowed_tables_json or []),
                    "blocked_columns": dict(r.blocked_columns_json or {}),
                    "max_rows": r.max_rows,
                    "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                }
                for r in rows
            ]

    def upsert_role_policy(
        self,
        project_id: str,
        *,
        external_role: str,
        allowed_tables: list[str],
        blocked_columns: dict[str, list[str]] | None = None,
        max_rows: int | None = None,
    ) -> dict[str, Any]:
        role = external_role.strip().lower()
        if not role:
            raise ValidationError("external_role must not be empty.")
        clean_tables = sorted({t.strip().lower() for t in allowed_tables if t.strip()})
        clean_blocked = {
            k.strip().lower(): sorted({c.strip().lower() for c in v if c.strip()})
            for k, v in (blocked_columns or {}).items()
            if k.strip()
        }
        now = _utcnow()
        with self._db.session() as sess:
            existing = sess.scalar(
                select(ProjectUserPolicyRow).where(
                    ProjectUserPolicyRow.project_id == project_id,
                    ProjectUserPolicyRow.external_role == role,
                )
            )
            if existing is None:
                existing = ProjectUserPolicyRow(
                    id=new_id("pup"),
                    project_id=project_id,
                    external_role=role,
                    allowed_tables_json=clean_tables,
                    blocked_columns_json=clean_blocked,
                    max_rows=(
                        max(1, min(int(max_rows), 500))
                        if max_rows is not None
                        else None
                    ),
                    created_at=now,
                    updated_at=now,
                )
                sess.add(existing)
            else:
                existing.allowed_tables_json = clean_tables
                existing.blocked_columns_json = clean_blocked
                existing.max_rows = (
                    max(1, min(int(max_rows), 500)) if max_rows is not None else None
                )
                existing.updated_at = now
            sess.execute(
                update(ProjectRow)
                .where(ProjectRow.id == project_id)
                .values(policy_version=ProjectRow.policy_version + 1, updated_at=now)
            )
            sess.flush()
            return {
                "id": existing.id,
                "project_id": existing.project_id,
                "external_role": existing.external_role,
                "allowed_tables": list(existing.allowed_tables_json or []),
                "blocked_columns": dict(existing.blocked_columns_json or {}),
                "max_rows": existing.max_rows,
                "updated_at": (
                    existing.updated_at.isoformat() if existing.updated_at else None
                ),
            }

    def delete_role_policy(self, project_id: str, external_role: str) -> bool:
        role = external_role.strip().lower()
        now = _utcnow()
        with self._db.session() as sess:
            res: CursorResult[Any] = sess.execute(  # type: ignore[assignment]
                delete(ProjectUserPolicyRow).where(
                    ProjectUserPolicyRow.project_id == project_id,
                    ProjectUserPolicyRow.external_role == role,
                )
            )
            deleted = bool(res.rowcount)
            if deleted:
                sess.execute(
                    update(ProjectRow)
                    .where(ProjectRow.id == project_id)
                    .values(
                        policy_version=ProjectRow.policy_version + 1, updated_at=now
                    )
                )
            return deleted


class ProjectAIConfigRepository:
    def __init__(self, db: ControlDatabase) -> None:
        self._db = db

    def get(self, project_id: str) -> dict[str, Any] | None:
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectAIConfigRow).where(
                    ProjectAIConfigRow.project_id == project_id
                )
            )
            if row is None:
                return None
            return {
                "id": row.id,
                "project_id": row.project_id,
                "provider": row.provider,
                "model": row.model,
                "base_url": row.base_url,
                "secret_ref_uri": row.secret_ref_uri,
                "has_api_key": bool(row.secret_vault_key),
                "secret_vault_key": row.secret_vault_key,
                "temperature": row.temperature,
                "max_rows": row.max_rows,
                "config_version": row.config_version,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }

    def upsert(
        self,
        project_id: str,
        *,
        provider: str,
        model: str,
        base_url: str = "",
        secret_ref_uri: str = "none://",
        secret_vault_key: str | None = None,
        temperature: float = 0.0,
        max_rows: int = 200,
    ) -> dict[str, Any]:
        now = _utcnow()
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectAIConfigRow).where(
                    ProjectAIConfigRow.project_id == project_id
                )
            )
            if row is None:
                row = ProjectAIConfigRow(
                    id=new_id("pai"),
                    project_id=project_id,
                    provider=provider.strip().lower(),
                    model=model.strip(),
                    base_url=base_url.strip(),
                    secret_ref_uri=secret_ref_uri.strip() or "none://",
                    secret_vault_key=secret_vault_key,
                    temperature=max(0.0, min(float(temperature), 2.0)),
                    max_rows=max(1, min(int(max_rows), 500)),
                    config_version=1,
                    updated_at=now,
                )
                sess.add(row)
                sess.flush()
            else:
                row.provider = provider.strip().lower()
                row.model = model.strip()
                row.base_url = base_url.strip()
                row.secret_ref_uri = secret_ref_uri.strip() or "none://"
                if secret_vault_key is not None:
                    row.secret_vault_key = secret_vault_key
                row.temperature = max(0.0, min(float(temperature), 2.0))
                row.max_rows = max(1, min(int(max_rows), 500))
                row.config_version += 1
                row.updated_at = now
                sess.flush()
            sess.execute(
                update(ProjectRow)
                .where(ProjectRow.id == project_id)
                .values(ai_config_id=row.id, updated_at=now)
            )
            return {
                "id": row.id,
                "project_id": row.project_id,
                "provider": row.provider,
                "model": row.model,
                "base_url": row.base_url,
                "secret_ref_uri": row.secret_ref_uri,
                "has_api_key": bool(row.secret_vault_key),
                "secret_vault_key": row.secret_vault_key,
                "temperature": row.temperature,
                "max_rows": row.max_rows,
                "config_version": row.config_version,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }

    def delete(self, project_id: str) -> dict[str, Any] | None:
        """Delete the project-specific AI config and reset project to inherit global AI."""
        now = _utcnow()
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectAIConfigRow).where(
                    ProjectAIConfigRow.project_id == project_id
                )
            )
            deleted_info: dict[str, Any] | None = None
            if row is not None:
                deleted_info = {
                    "id": row.id,
                    "provider": row.provider,
                    "model": row.model,
                    "secret_vault_key": row.secret_vault_key,
                }
                sess.delete(row)
            sess.execute(
                update(ProjectRow)
                .where(ProjectRow.id == project_id)
                .values(ai_config_id=None, inherit_global_ai=True, updated_at=now)
            )
            return deleted_info


class ProjectAPIKeyRepository:
    def __init__(self, db: ControlDatabase) -> None:
        import threading

        self._db = db
        self._used_lock = threading.Lock()
        self._last_marked: dict[str, float] = {}

    def create(
        self,
        *,
        project_id: str,
        name: str,
        key_prefix: str,
        key_hash: str,
        scopes: list[str] | None = None,
        rate_limit_rpm: int | None = None,
        expires_at: datetime | None = None,
        created_by: str = "admin",
    ) -> dict[str, Any]:
        clean_scopes = sorted(
            {s.strip().lower() for s in (scopes or ["chat"]) if s.strip()}
        ) or ["chat"]
        with self._db.session() as sess:
            existing = sess.scalar(
                select(ProjectAPIKeyRow).where(
                    ProjectAPIKeyRow.key_prefix == key_prefix
                )
            )
            if existing is not None:
                raise ConflictError("API key prefix collision; retry key generation.")
            row = ProjectAPIKeyRow(
                id=new_id("key"),
                project_id=project_id,
                name=(name.strip() or "default")[:128],
                key_prefix=key_prefix,
                key_hash=key_hash,
                scopes_json=clean_scopes,
                rate_limit_rpm=(
                    max(1, min(int(rate_limit_rpm), 10000)) if rate_limit_rpm else None
                ),
                expires_at=expires_at,
                created_at=_utcnow(),
                created_by=created_by,
            )
            sess.add(row)
            sess.flush()
            return _api_key_to_dict(row)

    def get_by_prefix_raw(self, key_prefix: str) -> ProjectAPIKeyRow | None:
        with self._db.session() as sess:
            return sess.scalar(
                select(ProjectAPIKeyRow).where(
                    ProjectAPIKeyRow.key_prefix == key_prefix
                )
            )

    def get(self, project_id: str, key_id: str) -> dict[str, Any] | None:
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectAPIKeyRow).where(
                    ProjectAPIKeyRow.id == key_id,
                    ProjectAPIKeyRow.project_id == project_id,
                )
            )
            return _api_key_to_dict(row) if row is not None else None

    def list_for_project(self, project_id: str) -> list[dict[str, Any]]:
        with self._db.session() as sess:
            rows = list(
                sess.scalars(
                    select(ProjectAPIKeyRow)
                    .where(ProjectAPIKeyRow.project_id == project_id)
                    .order_by(desc(ProjectAPIKeyRow.created_at))
                )
            )
            return [_api_key_to_dict(r) for r in rows]

    def mark_used(self, key_id: str, *, min_interval_seconds: float = 30.0) -> None:
        import time

        now = time.monotonic()
        with self._used_lock:
            prev = self._last_marked.get(key_id)
            if prev is not None and (now - prev) < min_interval_seconds:
                return
            if len(self._last_marked) > 5000:
                cutoff = now - min_interval_seconds
                for k in [k for k, ts in self._last_marked.items() if ts < cutoff]:
                    self._last_marked.pop(k, None)
            self._last_marked[key_id] = now
        with self._db.session() as sess:
            sess.execute(
                update(ProjectAPIKeyRow)
                .where(ProjectAPIKeyRow.id == key_id)
                .values(last_used_at=_utcnow())
            )

    def revoke(self, project_id: str, key_id: str) -> dict[str, Any]:
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectAPIKeyRow).where(
                    ProjectAPIKeyRow.id == key_id,
                    ProjectAPIKeyRow.project_id == project_id,
                )
            )
            if row is None:
                raise NotFoundError("API key not found.", details={"key_id": key_id})
            if row.revoked_at is None:
                row.revoked_at = _utcnow()
            sess.flush()
            return _api_key_to_dict(row)

    def update_metadata(
        self,
        project_id: str,
        key_id: str,
        *,
        name: str | None = None,
        rate_limit_rpm: int | None = None,
        clear_rate_limit: bool = False,
        scopes: list[str] | None = None,
        expires_at: datetime | None = None,
        clear_expires_at: bool = False,
    ) -> dict[str, Any]:
        """Update non-secret editable metadata for a key owned by ``project_id``."""
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectAPIKeyRow).where(
                    ProjectAPIKeyRow.id == key_id,
                    ProjectAPIKeyRow.project_id == project_id,
                )
            )
            if row is None:
                raise NotFoundError("API key not found.", details={"key_id": key_id})
            if name is not None:
                clean_name = name.strip()[:128]
                if not clean_name:
                    raise ValidationError("API key label must not be empty.")
                row.name = clean_name
            if clear_rate_limit:
                row.rate_limit_rpm = None
            elif rate_limit_rpm is not None:
                row.rate_limit_rpm = max(1, min(int(rate_limit_rpm), 10000))
            if scopes is not None:
                clean_scopes = sorted({s.strip().lower() for s in scopes if s.strip()})
                if not clean_scopes:
                    raise ValidationError("API key must have at least one scope.")
                row.scopes_json = clean_scopes
            if clear_expires_at:
                row.expires_at = None
            elif expires_at is not None:
                row.expires_at = expires_at
            sess.flush()
            return _api_key_to_dict(row)

    def delete(self, project_id: str, key_id: str) -> dict[str, Any]:
        """Permanently delete a key record owned by ``project_id``."""
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectAPIKeyRow).where(
                    ProjectAPIKeyRow.id == key_id,
                    ProjectAPIKeyRow.project_id == project_id,
                )
            )
            if row is None:
                raise NotFoundError("API key not found.", details={"key_id": key_id})
            snapshot = _api_key_to_dict(row)
            sess.delete(row)
            return snapshot

    def revoke_all_for_project(self, project_id: str) -> int:
        now = _utcnow()
        with self._db.session() as sess:
            res: CursorResult[Any] = sess.execute(  # type: ignore[assignment]
                update(ProjectAPIKeyRow)
                .where(
                    ProjectAPIKeyRow.project_id == project_id,
                    ProjectAPIKeyRow.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            return int(res.rowcount or 0)


def _session_to_dict(row: ProjectSessionMappingRow) -> dict[str, Any]:
    upd = row.updated_at or row.last_used_at or row.created_at
    return {
        "id": row.id,
        "project_id": row.project_id,
        "external_user_id": row.external_user_id,
        "external_session_id": row.external_session_id,
        "session_id": row.external_session_id,
        "internal_session_id": row.internal_session_id,
        "source_id": row.source_id,
        "snapshot_id": row.snapshot_id,
        "title": (row.title or "New conversation").strip() or "New conversation",
        "rolling_summary": row.rolling_summary or "",
        "message_count": int(row.message_count or 0),
        "last_message": row.last_message_preview or "",
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": upd.isoformat() if upd else None,
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
    }


def _message_to_dict(row: ProjectChatMessageRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "session_id": row.external_session_id,
        "seq": int(row.seq),
        "role": row.role,
        "content": row.content,
        "sql": row.sql_text,
        "referenced_tables": list(row.referenced_tables_json or []),
        "summary": row.summary_text,
        "table_meta": row.table_meta_json,
        "structured_output": row.structured_output_json,
        "trace": row.trace_json,
        "snapshot_id": row.snapshot_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _derive_session_title(text: str, *, fallback: str = "New conversation") -> str:
    clean = " ".join((text or "").replace("\r", " ").replace("\n", " ").split()).strip()
    if not clean:
        return fallback
    return clean[:60]


class ProjectSessionRepository:
    def __init__(self, db: ControlDatabase) -> None:
        self._db = db
        self._lock_guard = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}

    def _get_lock(self, session_mapping_id: str) -> threading.Lock:
        with self._lock_guard:
            lk = self._session_locks.get(session_mapping_id)
            if lk is None:
                lk = threading.Lock()
                self._session_locks[session_mapping_id] = lk
            return lk

    def get_or_create(
        self,
        *,
        project_id: str,
        external_user_id: str,
        external_session_id: str,
        source_id: str,
        snapshot_id: str | None = None,
        title: str | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> dict[str, Any]:
        ext_user = (external_user_id or "_shared").strip()[:200] or "_shared"
        ext_sess = (external_session_id or "default").strip()[:128] or "default"
        now = _utcnow()
        clean_title = (title or "").strip()[:200]
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectSessionMappingRow).where(
                    ProjectSessionMappingRow.project_id == project_id,
                    ProjectSessionMappingRow.external_user_id == ext_user,
                    ProjectSessionMappingRow.external_session_id == ext_sess,
                )
            )
            if row is None:
                internal_id = f"p_{project_id}_u_{new_id('ses')}"
                c_at = created_at or now
                u_at = updated_at or c_at
                row = ProjectSessionMappingRow(
                    id=new_id("psm"),
                    project_id=project_id,
                    external_user_id=ext_user,
                    external_session_id=ext_sess,
                    internal_session_id=internal_id,
                    source_id=source_id,
                    snapshot_id=snapshot_id,
                    title=clean_title or "New conversation",
                    rolling_summary="",
                    message_count=0,
                    last_message_preview="",
                    created_at=c_at,
                    updated_at=u_at,
                    last_used_at=u_at,
                )
                sess.add(row)
                sess.flush()
            else:
                row.last_used_at = now
                if snapshot_id:
                    row.snapshot_id = snapshot_id
                if clean_title and (not row.title or row.title == "New conversation"):
                    row.title = clean_title
                sess.flush()
            return _session_to_dict(row)

    def create_session(
        self,
        *,
        project_id: str,
        external_user_id: str,
        source_id: str,
        snapshot_id: str | None = None,
        external_session_id: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        ext_sess = (external_session_id or "").strip()[:128] or new_id("ses")
        return self.get_or_create(
            project_id=project_id,
            external_user_id=external_user_id,
            external_session_id=ext_sess,
            source_id=source_id,
            snapshot_id=snapshot_id,
            title=title or "New conversation",
        )

    def list_sessions(
        self,
        *,
        project_id: str,
        external_user_id: str,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        ext_user = (external_user_id or "_shared").strip()[:200] or "_shared"
        capped = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        with self._db.session() as sess:
            base_filter = (
                ProjectSessionMappingRow.project_id == project_id,
                ProjectSessionMappingRow.external_user_id == ext_user,
            )
            total = int(
                sess.scalar(
                    select(func.count())
                    .select_from(ProjectSessionMappingRow)
                    .where(*base_filter)
                )
                or 0
            )
            rows = list(
                sess.scalars(
                    select(ProjectSessionMappingRow)
                    .where(*base_filter)
                    .order_by(
                        desc(ProjectSessionMappingRow.updated_at),
                        desc(ProjectSessionMappingRow.last_used_at),
                        desc(ProjectSessionMappingRow.id),
                    )
                    .offset(off)
                    .limit(capped)
                )
            )
            return [_session_to_dict(r) for r in rows], total

    def rename_owned(
        self,
        *,
        project_id: str,
        external_user_id: str,
        external_session_id: str,
        title: str,
    ) -> dict[str, Any] | None:
        ext_user = (external_user_id or "_shared").strip()[:200] or "_shared"
        clean_title = (title or "").strip()[:200]
        if not clean_title:
            raise ValidationError("Session title must not be empty.")
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectSessionMappingRow).where(
                    ProjectSessionMappingRow.project_id == project_id,
                    ProjectSessionMappingRow.external_user_id == ext_user,
                    ProjectSessionMappingRow.external_session_id == external_session_id,
                )
            )
            if row is None:
                return None
            row.title = clean_title
            row.updated_at = _utcnow()
            sess.flush()
            return _session_to_dict(row)

    def find_owned(
        self,
        *,
        project_id: str,
        external_user_id: str,
        external_session_id: str,
    ) -> dict[str, Any] | None:
        ext_user = (external_user_id or "_shared").strip()[:200] or "_shared"
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectSessionMappingRow).where(
                    ProjectSessionMappingRow.project_id == project_id,
                    ProjectSessionMappingRow.external_user_id == ext_user,
                    ProjectSessionMappingRow.external_session_id == external_session_id,
                )
            )
            return _session_to_dict(row) if row is not None else None

    def get_messages(
        self,
        *,
        project_id: str,
        external_user_id: str,
        external_session_id: str,
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], int]:
        """Return ``(session_dict, ordered_messages, total_count)`` strictly scoped."""
        ext_user = (external_user_id or "_shared").strip()[:200] or "_shared"
        capped = max(1, min(int(limit), 500))
        off = max(0, int(offset))
        with self._db.session() as sess:
            srow = sess.scalar(
                select(ProjectSessionMappingRow).where(
                    ProjectSessionMappingRow.project_id == project_id,
                    ProjectSessionMappingRow.external_user_id == ext_user,
                    ProjectSessionMappingRow.external_session_id == external_session_id,
                )
            )
            if srow is None:
                return None, [], 0
            total = int(
                sess.scalar(
                    select(func.count())
                    .select_from(ProjectChatMessageRow)
                    .where(ProjectChatMessageRow.session_mapping_id == srow.id)
                )
                or 0
            )
            rows = list(
                sess.scalars(
                    select(ProjectChatMessageRow)
                    .where(ProjectChatMessageRow.session_mapping_id == srow.id)
                    .order_by(ProjectChatMessageRow.seq)
                    .offset(off)
                    .limit(capped)
                )
            )
            return _session_to_dict(srow), [_message_to_dict(r) for r in rows], total

    def get_recent_messages(
        self,
        *,
        session_mapping_id: str,
        limit: int = 24,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 100))
        with self._db.session() as sess:
            rows = list(
                sess.scalars(
                    select(ProjectChatMessageRow)
                    .where(
                        ProjectChatMessageRow.session_mapping_id == session_mapping_id
                    )
                    .order_by(desc(ProjectChatMessageRow.seq))
                    .limit(capped)
                )
            )
            rows.reverse()
            return [_message_to_dict(r) for r in rows]

    def find_by_idempotency_key(
        self,
        *,
        session_mapping_id: str,
        idempotency_key: str,
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Return existing ``(user_msg, assistant_msg)`` pair if already persisted for retry key."""
        clean_key = (idempotency_key or "").strip()[:120]
        if not clean_key:
            return None
        with self._db.session() as sess:
            u_row = sess.scalar(
                select(ProjectChatMessageRow).where(
                    ProjectChatMessageRow.session_mapping_id == session_mapping_id,
                    ProjectChatMessageRow.idempotency_key == f"u:{clean_key}",
                )
            )
            a_row = sess.scalar(
                select(ProjectChatMessageRow).where(
                    ProjectChatMessageRow.session_mapping_id == session_mapping_id,
                    ProjectChatMessageRow.idempotency_key == f"a:{clean_key}",
                )
            )
            if u_row is not None and a_row is not None:
                return _message_to_dict(u_row), _message_to_dict(a_row)
            return None

    def append_exchange(
        self,
        *,
        session_mapping_id: str,
        user_content: str,
        assistant_content: str,
        idempotency_key: str | None = None,
        sql_text: str | None = None,
        referenced_tables: list[str] | None = None,
        summary_text: str | None = None,
        table_meta: dict[str, Any] | None = None,
        structured_output: dict[str, Any] | None = None,
        trace: dict[str, Any] | None = None,
        snapshot_id: str | None = None,
        prior_legacy_messages: list[dict[str, str]] | None = None,
        rolling_window: int = 12,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Atomically persist ``(user, assistant)`` exchange with monotonic ``seq``."""
        clean_idemp = (idempotency_key or "").strip()[:120] or None
        u_idemp = f"u:{clean_idemp}" if clean_idemp else None
        a_idemp = f"a:{clean_idemp}" if clean_idemp else None

        lk = self._get_lock(session_mapping_id)
        with lk, self._db.session() as sess:
            srow = sess.scalar(
                select(ProjectSessionMappingRow).where(
                    ProjectSessionMappingRow.id == session_mapping_id
                )
            )
            if srow is None:
                raise NotFoundError("Session not found.")

            # Idempotency retry check inside lock
            if u_idemp and a_idemp:
                existing_u = sess.scalar(
                    select(ProjectChatMessageRow).where(
                        ProjectChatMessageRow.session_mapping_id == session_mapping_id,
                        ProjectChatMessageRow.idempotency_key == u_idemp,
                    )
                )
                existing_a = sess.scalar(
                    select(ProjectChatMessageRow).where(
                        ProjectChatMessageRow.session_mapping_id == session_mapping_id,
                        ProjectChatMessageRow.idempotency_key == a_idemp,
                    )
                )
                if existing_u is not None and existing_a is not None:
                    return _message_to_dict(existing_u), _message_to_dict(existing_a)

            cur_seq = int(
                sess.scalar(
                    select(func.max(ProjectChatMessageRow.seq)).where(
                        ProjectChatMessageRow.session_mapping_id == session_mapping_id
                    )
                )
                or 0
            )
            now = _utcnow()

            # Legacy compatibility: only seed caller-supplied history when session is brand-new/empty
            if cur_seq == 0 and prior_legacy_messages:
                for pm in prior_legacy_messages[-20:]:
                    role = str(pm.get("role") or "").lower()
                    body = str(pm.get("content") or "").strip()
                    if role not in ("user", "assistant") or not body:
                        continue
                    cur_seq += 1
                    sess.add(
                        ProjectChatMessageRow(
                            id=new_id("msg"),
                            session_mapping_id=srow.id,
                            project_id=srow.project_id,
                            external_user_id=srow.external_user_id,
                            external_session_id=srow.external_session_id,
                            seq=cur_seq,
                            role=role,
                            content=body,
                            created_at=now,
                            updated_at=now,
                        )
                    )

            cur_seq += 1
            u_row = ProjectChatMessageRow(
                id=new_id("msg"),
                session_mapping_id=srow.id,
                project_id=srow.project_id,
                external_user_id=srow.external_user_id,
                external_session_id=srow.external_session_id,
                seq=cur_seq,
                role="user",
                content=user_content,
                idempotency_key=u_idemp,
                snapshot_id=snapshot_id,
                created_at=now,
                updated_at=now,
            )
            sess.add(u_row)

            cur_seq += 1
            a_row = ProjectChatMessageRow(
                id=new_id("msg"),
                session_mapping_id=srow.id,
                project_id=srow.project_id,
                external_user_id=srow.external_user_id,
                external_session_id=srow.external_session_id,
                seq=cur_seq,
                role="assistant",
                content=assistant_content,
                idempotency_key=a_idemp,
                sql_text=sql_text or None,
                referenced_tables_json=list(referenced_tables or []),
                summary_text=summary_text or None,
                table_meta_json=table_meta,
                structured_output_json=structured_output,
                trace_json=trace,
                snapshot_id=snapshot_id,
                created_at=now,
                updated_at=now,
            )
            sess.add(a_row)
            sess.flush()

            # Update denormalized session metadata & deterministic rolling summary for long threads
            srow.message_count = cur_seq
            srow.last_message_preview = assistant_content.replace("\n", " ").strip()[
                :500
            ]
            if not srow.title or srow.title == "New conversation":
                srow.title = _derive_session_title(user_content)
            if snapshot_id:
                srow.snapshot_id = snapshot_id
            srow.updated_at = now
            srow.last_used_at = now

            if cur_seq > rolling_window:
                older = list(
                    sess.scalars(
                        select(ProjectChatMessageRow)
                        .where(
                            ProjectChatMessageRow.session_mapping_id == srow.id,
                            ProjectChatMessageRow.seq <= cur_seq - rolling_window,
                        )
                        .order_by(ProjectChatMessageRow.seq)
                    )
                )
                bullets: list[str] = []
                for om in older[-16:]:
                    prefix = "U" if om.role == "user" else "A"
                    snippet = " ".join(om.content.split())[:100]
                    bullets.append(f"{prefix}: {snippet}")
                srow.rolling_summary = " | ".join(bullets)[:1500]
            sess.flush()
            return _message_to_dict(u_row), _message_to_dict(a_row)

    def import_messages_idempotent(
        self,
        *,
        session_mapping_id: str,
        messages: list[dict[str, Any]],
    ) -> tuple[int, int]:
        """Safely import historical messages without duplicates (returns ``(imported, skipped)``)."""
        imported = 0
        skipped = 0
        lk = self._get_lock(session_mapping_id)
        with lk, self._db.session() as sess:
            srow = sess.scalar(
                select(ProjectSessionMappingRow).where(
                    ProjectSessionMappingRow.id == session_mapping_id
                )
            )
            if srow is None:
                raise NotFoundError("Session not found.")
            cur_seq = int(
                sess.scalar(
                    select(func.max(ProjectChatMessageRow.seq)).where(
                        ProjectChatMessageRow.session_mapping_id == session_mapping_id
                    )
                )
                or 0
            )
            last_content = srow.last_message_preview or ""
            last_dt = srow.updated_at or srow.created_at or _utcnow()
            first_user_title = ""
            for idx, m in enumerate(messages):
                role = str(m.get("role") or "").lower()
                content = str(m.get("content") or "").strip()
                if role not in ("user", "assistant") or not content:
                    skipped += 1
                    continue
                ext_id = str(m.get("external_id") or m.get("id") or f"{idx}").strip()[
                    :100
                ]
                idemp = f"mig:{ext_id}"
                exists = sess.scalar(
                    select(ProjectChatMessageRow.id).where(
                        ProjectChatMessageRow.session_mapping_id == session_mapping_id,
                        ProjectChatMessageRow.idempotency_key == idemp,
                    )
                )
                if exists is not None:
                    skipped += 1
                    continue
                raw_ts = m.get("created_at")
                msg_dt = _utcnow()
                if isinstance(raw_ts, str) and raw_ts.strip():
                    try:
                        parsed = datetime.fromisoformat(
                            raw_ts.strip().replace("Z", "+00:00")
                        )
                        msg_dt = _as_utc(parsed) or _utcnow()
                    except ValueError:
                        msg_dt = _utcnow()
                cur_seq += 1
                sess.add(
                    ProjectChatMessageRow(
                        id=new_id("msg"),
                        session_mapping_id=srow.id,
                        project_id=srow.project_id,
                        external_user_id=srow.external_user_id,
                        external_session_id=srow.external_session_id,
                        seq=cur_seq,
                        role=role,
                        content=content,
                        idempotency_key=idemp,
                        created_at=msg_dt,
                        updated_at=msg_dt,
                    )
                )
                if role == "user" and not first_user_title:
                    first_user_title = _derive_session_title(content)
                last_content = content.replace("\n", " ").strip()[:500]
                last_dt = msg_dt
                imported += 1
            if imported > 0:
                srow.message_count = cur_seq
                srow.last_message_preview = last_content
                srow.updated_at = last_dt
                srow.last_used_at = last_dt
                if (
                    not srow.title or srow.title == "New conversation"
                ) and first_user_title:
                    srow.title = first_user_title
                sess.flush()
        return imported, skipped

    def list_all_for_project(
        self,
        project_id: str,
        *,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List recent sessions across all users for admin inspection inside RAD-SDB."""
        capped = max(1, min(int(limit), 200))
        with self._db.session() as sess:
            rows = list(
                sess.scalars(
                    select(ProjectSessionMappingRow)
                    .where(ProjectSessionMappingRow.project_id == project_id)
                    .order_by(
                        desc(ProjectSessionMappingRow.updated_at),
                        desc(ProjectSessionMappingRow.last_used_at),
                        desc(ProjectSessionMappingRow.id),
                    )
                    .limit(capped)
                )
            )
            return [_session_to_dict(r) for r in rows]

    def list_internal_ids_for_project(self, project_id: str) -> list[tuple[str, str]]:
        """Return ``(source_id, internal_session_id)`` tuples for cleanup on delete."""
        with self._db.session() as sess:
            rows = list(
                sess.scalars(
                    select(ProjectSessionMappingRow).where(
                        ProjectSessionMappingRow.project_id == project_id
                    )
                )
            )
            return [(r.source_id, r.internal_session_id) for r in rows]

    def delete_owned(
        self,
        *,
        project_id: str,
        external_user_id: str,
        external_session_id: str,
    ) -> tuple[str, str] | None:
        """Delete one scoped session mapping + cascading messages and return ``(source_id, internal_session_id)``."""
        ext_user = (external_user_id or "_shared").strip()[:200] or "_shared"
        with self._db.session() as sess:
            row = sess.scalar(
                select(ProjectSessionMappingRow).where(
                    ProjectSessionMappingRow.project_id == project_id,
                    ProjectSessionMappingRow.external_user_id == ext_user,
                    ProjectSessionMappingRow.external_session_id == external_session_id,
                )
            )
            if row is None:
                return None
            out = (row.source_id, row.internal_session_id)
            sess.execute(
                delete(ProjectChatMessageRow).where(
                    ProjectChatMessageRow.session_mapping_id == row.id
                )
            )
            sess.delete(row)
            return out

    def prune_expired_sessions(
        self,
        *,
        project_id: str | None = None,
        retention_days: int = 0,
    ) -> int:
        """Delete sessions older than ``retention_days`` (0 = no-op) and cascade their messages."""
        days = int(retention_days or 0)
        if days <= 0:
            return 0
        cutoff = _utcnow() - timedelta(days=days)
        with self._db.session() as sess:
            conds = [ProjectSessionMappingRow.updated_at < cutoff]
            if project_id:
                conds.append(ProjectSessionMappingRow.project_id == project_id)
            sids = list(
                sess.scalars(select(ProjectSessionMappingRow.id).where(*conds)).all()
            )
            if not sids:
                return 0
            sess.execute(
                delete(ProjectChatMessageRow).where(
                    ProjectChatMessageRow.session_mapping_id.in_(sids)
                )
            )
            sess.execute(
                delete(ProjectSessionMappingRow).where(ProjectSessionMappingRow.id.in_(sids))
            )
            return len(sids)


class ProjectLogRepository:
    def __init__(self, db: ControlDatabase) -> None:
        self._db = db

    def record_request(
        self,
        *,
        request_id: str,
        project_id: str,
        endpoint: str,
        status_code: int,
        duration_ms: float,
        api_key_id: str | None = None,
        external_user_id: str | None = None,
        error_code: str | None = None,
        stream: bool = False,
        provider_used: str | None = None,
        model_used: str | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        total_tokens: int | None = None,
    ) -> None:
        with self._db.session() as sess:
            sess.add(
                ProjectRequestLogRow(
                    id=new_id("reqlog"),
                    request_id=request_id,
                    project_id=project_id,
                    api_key_id=api_key_id,
                    external_user_id=external_user_id,
                    endpoint=endpoint,
                    status_code=int(status_code),
                    error_code=error_code,
                    duration_ms=round(float(duration_ms), 2),
                    stream=bool(stream),
                    provider_used=provider_used,
                    model_used=model_used,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    created_at=_utcnow(),
                )
            )

    def list_requests(
        self,
        *,
        project_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 200))
        with self._db.session() as sess:
            stmt = select(ProjectRequestLogRow)
            if project_id:
                stmt = stmt.where(ProjectRequestLogRow.project_id == project_id)
            rows = list(
                sess.scalars(
                    stmt.order_by(desc(ProjectRequestLogRow.created_at)).limit(capped)
                )
            )
            return [
                {
                    "id": r.id,
                    "request_id": r.request_id,
                    "project_id": r.project_id,
                    "api_key_id": r.api_key_id,
                    "external_user_id": r.external_user_id,
                    "endpoint": r.endpoint,
                    "status_code": r.status_code,
                    "error_code": r.error_code,
                    "duration_ms": r.duration_ms,
                    "stream": bool(r.stream),
                    "provider_used": r.provider_used,
                    "model_used": r.model_used,
                    "prompt_tokens": r.prompt_tokens,
                    "completion_tokens": r.completion_tokens,
                    "total_tokens": r.total_tokens,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ]

    def last_request_map(self, project_ids: list[str]) -> dict[str, str]:
        if not project_ids:
            return {}
        with self._db.session() as sess:
            rows = sess.execute(
                select(
                    ProjectRequestLogRow.project_id,
                    func.max(ProjectRequestLogRow.created_at),
                )
                .where(ProjectRequestLogRow.project_id.in_(project_ids))
                .group_by(ProjectRequestLogRow.project_id)
            ).all()
            return {pid: ts.isoformat() for pid, ts in rows if ts is not None}

    def prune_older_than(self, days: int) -> int:
        cutoff = _utcnow() - timedelta(days=max(1, int(days)))
        with self._db.session() as sess:
            res: CursorResult[Any] = sess.execute(  # type: ignore[assignment]
                delete(ProjectRequestLogRow).where(
                    ProjectRequestLogRow.created_at < cutoff
                )
            )
            return int(res.rowcount or 0)


class ProjectAuditRepository:
    def __init__(self, db: ControlDatabase) -> None:
        self._db = db

    def record(
        self,
        *,
        action: str,
        actor: str = "admin",
        project_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        # Never allow obvious secret keys to sneak into audit details
        safe_details = {
            k: v
            for k, v in (details or {}).items()
            if not any(
                tok in k.lower()
                for tok in ("secret", "password", "api_key", "raw_key", "token")
            )
        }
        with self._db.session() as sess:
            sess.add(
                ProjectAuditLogRow(
                    id=new_id("aud"),
                    project_id=project_id,
                    actor=actor,
                    action=action,
                    details_json=safe_details,
                    created_at=_utcnow(),
                )
            )

    def list(
        self, *, project_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 200))
        with self._db.session() as sess:
            stmt = select(ProjectAuditLogRow)
            if project_id:
                stmt = stmt.where(ProjectAuditLogRow.project_id == project_id)
            rows = list(
                sess.scalars(
                    stmt.order_by(desc(ProjectAuditLogRow.created_at)).limit(capped)
                )
            )
            return [
                {
                    "id": r.id,
                    "project_id": r.project_id,
                    "actor": r.actor,
                    "action": r.action,
                    "details": dict(r.details_json or {}),
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ]
