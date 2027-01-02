"""SQLAlchemy ORM tables for the RAD-SDB Multi-Project Control Plane.

Uses an isolated ``ControlBase`` (separate from ``storage.base.Base``) so these
tables are NEVER created inside customer operational databases when
``storage_mode="in_db"``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ControlBase(DeclarativeBase):
    """Declarative base exclusively for the central RAD-SDB control database."""


class ProjectRow(ControlBase):
    """Registered external software integration bound to one source & snapshot."""

    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    external_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    workspace_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    source_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    active_snapshot_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    inherit_global_ai: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    ai_config_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Trust model for end-user identity: shared_project (opt-in) | signed_hmac
    trust_mode: Mapped[str] = mapped_column(String(32), default="shared_project", nullable=False)
    user_signing_secret_vault_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    max_rows: Mapped[int] = mapped_column(Integer, default=200, nullable=False)
    rate_limit_rpm: Mapped[int] = mapped_column(Integer, default=60, nullable=False)
    expose_response: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    expose_sql: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    expose_tables: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    expose_structure: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    expose_trace: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    allow_system_catalogs: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    chat_retention_days: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Lifecycle: draft | active | paused | archived | deletion_pending | deleted
    status: Mapped[str] = mapped_column(String(32), default="draft", nullable=False, index=True)
    policy_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_projects_ws_status", "workspace_id", "status"),
    )


class ProjectTablePermissionRow(ControlBase):
    """Normalized table- and column-level authorization rules per project."""

    __tablename__ = "project_table_permissions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    schema_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    table_name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_allowed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    blocked_columns_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("project_id", "schema_name", "table_name", name="uq_proj_table_perm"),
    )


class ProjectAIConfigRow(ControlBase):
    """Project-specific AI provider/model settings (secret lives in SecretVault)."""

    __tablename__ = "project_ai_configs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="builtin")
    model: Mapped[str] = mapped_column(String(200), nullable=False, default="udb-deterministic-v1")
    base_url: Mapped[str] = mapped_column(String(512), default="")
    secret_ref_uri: Mapped[str] = mapped_column(String(512), default="none://")
    secret_vault_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    temperature: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    max_rows: Mapped[int] = mapped_column(Integer, default=200, nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ProjectAPIKeyRow(ControlBase):
    """Hashed runtime API credentials scoped to exactly one project."""

    __tablename__ = "project_api_keys"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False, default="default")
    key_prefix: Mapped[str] = mapped_column(String(32), nullable=False, unique=True, index=True)
    key_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    scopes_json: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["chat"])
    rate_limit_rpm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    created_by: Mapped[str] = mapped_column(String(128), default="admin")


class ProjectUserPolicyRow(ControlBase):
    """Optional role-based table/column restrictions within a project."""

    __tablename__ = "project_user_policies"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    external_role: Mapped[str] = mapped_column(String(100), nullable=False)
    allowed_tables_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    blocked_columns_json: Mapped[dict[str, list[str]]] = mapped_column(JSON, default=dict)
    max_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (
        UniqueConstraint("project_id", "external_role", name="uq_proj_user_role"),
    )


class ProjectSessionMappingRow(ControlBase):
    """Strict project + external user binding for conversation sessions."""

    __tablename__ = "project_session_mappings"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    external_user_id: Mapped[str] = mapped_column(String(200), nullable=False, default="_shared")
    external_session_id: Mapped[str] = mapped_column(String(128), nullable=False)
    internal_session_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    source_id: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(200), default="New conversation", nullable=False)
    rolling_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    message_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_message_preview: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (
        UniqueConstraint(
            "project_id", "external_user_id", "external_session_id", name="uq_proj_user_ext_sess"
        ),
        Index("ix_proj_sess_proj_user_upd", "project_id", "external_user_id", "updated_at"),
    )


class ProjectChatMessageRow(ControlBase):
    """Authoritative centralized chat messages isolated by (project, user, session).

    Stored strictly in RAD-SDB's control database so customer source databases
    are never modified and external chat apps need zero local message tables.
    """

    __tablename__ = "project_chat_messages"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_mapping_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("project_session_mappings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    external_user_id: Mapped[str] = mapped_column(String(200), nullable=False)
    external_session_id: Mapped[str] = mapped_column(String(128), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    sql_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    referenced_tables_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    summary_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    table_meta_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    structured_output_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    trace_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("session_mapping_id", "seq", name="uq_pcm_session_seq"),
        UniqueConstraint("session_mapping_id", "idempotency_key", name="uq_pcm_session_idemp"),
        Index("ix_pcm_scope_order", "project_id", "external_user_id", "external_session_id", "seq"),
    )


class ProjectRequestLogRow(ControlBase):
    """Non-secret runtime request telemetry (never stores keys, prompts, or rows)."""

    __tablename__ = "project_request_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    api_key_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    external_user_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    endpoint: Mapped[str] = mapped_column(String(128), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duration_ms: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    stream: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    provider_used: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_used: Mapped[str | None] = mapped_column(String(200), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)

    __table_args__ = (
        Index("ix_proj_req_logs_proj_time", "project_id", "created_at"),
    )


class ProjectAuditLogRow(ControlBase):
    """Minimal administrative audit trail (survives project archival/deletion)."""

    __tablename__ = "project_audit_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="admin")
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    details_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
