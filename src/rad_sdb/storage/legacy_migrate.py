"""Safe, idempotent, non-destructive migrator from legacy separate SQLite stores into connected DBs.

Copies ``project_session_mappings`` and ``project_chat_messages`` from ``control.db``
into each project's connected source database ``_udb_chat_sessions`` / ``_udb_chat_turns``.
NEVER deletes or modifies legacy SQLite files (``control.db``, ``metadata.db``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from rad_sdb.core.secrets import SecretResolver

from .connection_registry import ConnectionRegistry
from .control_db import ControlDatabase
from .control_models import ProjectChatMessageRow, ProjectRow, ProjectSessionMappingRow
from .in_db_manager import InDBCatalogManager


@dataclass
class MigrationReport:
    dry_run: bool
    projects_checked: int = 0
    sessions_migrated: int = 0
    messages_migrated: int = 0
    messages_skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "projects_checked": self.projects_checked,
            "sessions_migrated": self.sessions_migrated,
            "messages_migrated": self.messages_migrated,
            "messages_skipped": self.messages_skipped,
            "errors": list(self.errors),
        }


def migrate_control_chat_to_in_db(
    *,
    control_db: ControlDatabase,
    connections: ConnectionRegistry,
    secret_resolver: SecretResolver,
    pg_schema: str = "udb_meta",
    dry_run: bool = True,
    allow_sidecar_catalog: bool = False,
) -> MigrationReport:
    """Copy legacy centralized chat rows from ``control.db`` into each project's connected DB.

    Idempotent: uses ``idempotency_key="mig:<msg_id>"`` inside ``_udb_chat_turns`` so
    re-running never duplicates messages. Original rows in ``control.db`` are never deleted.
    """
    report = MigrationReport(dry_run=dry_run)
    manager = InDBCatalogManager(
        secret_resolver,
        pg_schema=pg_schema,
        allow_sidecar_catalog=allow_sidecar_catalog,
    )
    try:
        with control_db.session() as sess:
            projects = list(
                sess.scalars(select(ProjectRow).where(ProjectRow.status != "deleted")).all()
            )
            proj_data = [
                (p.id, p.workspace_id, p.source_id, p.name)
                for p in projects
            ]
            session_rows = list(sess.scalars(select(ProjectSessionMappingRow)).all())
            by_proj: dict[str, list[dict[str, Any]]] = {}
            for sm in session_rows:
                msgs = list(
                    sess.scalars(
                        select(ProjectChatMessageRow)
                        .where(ProjectChatMessageRow.session_mapping_id == sm.id)
                        .order_by(ProjectChatMessageRow.seq, ProjectChatMessageRow.created_at)
                    ).all()
                )
                by_proj.setdefault(sm.project_id, []).append(
                    {
                        "external_user_id": sm.external_user_id,
                        "external_session_id": sm.external_session_id,
                        "title": sm.title,
                        "created_at": sm.created_at,
                        "updated_at": sm.updated_at,
                        "messages": [
                            {
                                "id": m.id,
                                "role": m.role,
                                "content": m.content,
                                "created_at": m.created_at.isoformat() if m.created_at else None,
                            }
                            for m in msgs
                        ],
                    }
                )

        for pid, ws_id, src_id, pname in proj_data:
            sessions = by_proj.get(pid) or []
            if not sessions:
                continue
            report.projects_checked += 1
            if not src_id:
                report.errors.append(f"Project '{pname}' ({pid}): no source_id bound.")
                continue
            src = connections.get(ws_id, src_id)
            if src is None:
                report.errors.append(
                    f"Project '{pname}' ({pid}): source '{src_id}' not found in connections registry."
                )
                continue
            if dry_run:
                report.sessions_migrated += len(sessions)
                report.messages_migrated += sum(len(s["messages"]) for s in sessions)
                continue
            try:
                store = manager.get_store(src)
                for s in sessions:
                    smap = store.get_or_create_scoped_session(
                        ws_id,
                        project_id=pid,
                        user_id=str(s["external_user_id"] or "_shared"),
                        external_session_id=str(s["external_session_id"]),
                        title=str(s["title"] or "New conversation"),
                        created_at=s["created_at"],
                        updated_at=s["updated_at"],
                    )
                    imp, skip = store.import_scoped_messages_idempotent(
                        smap["internal_session_id"], s["messages"]
                    )
                    report.sessions_migrated += 1
                    report.messages_migrated += imp
                    report.messages_skipped += skip
            except Exception as exc:
                report.errors.append(f"Project '{pname}' ({pid}): {exc}")
    finally:
        manager.dispose_all()
    return report
