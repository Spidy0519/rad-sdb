"""FastAPI routers for Projects Admin API (/api/v1/projects/*, /api/v1/integrations/*)
and the stable Public Runtime API (/v1/chat/completions, /v1/project/me, /v1/catalog/status).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from rad_sdb.core.errors import (
    AIProviderUnavailableError,
    CatalogNotReadyError,
    NotFoundError,
    QueryRejectedError,
    SourceUnavailableError,
    UDBError,
    ValidationError,
)
from rad_sdb.core.ids import new_id
from rad_sdb.core.logging import get_logger
from rad_sdb.core.vault import SecretVault
from rad_sdb.metadata.models import DataSource

from .auth import Principal, get_principal
from .project_auth import (
    ProjectPrincipal,
    generate_project_api_key,
    get_project_principal,
    get_project_read_principal,
)
from .project_runtime import (
    ProjectAIManagerPool,
    ProjectRuntimeContext,
    build_effective_sql_policy,
    check_project_readiness,
)

logger = get_logger("rad_sdb.apps.api.projects")


def _parse_int_field(val: Any, field_name: str) -> int:
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"'{field_name}' must be a valid integer.") from exc


def _parse_float_field(val: Any, field_name: str) -> float:
    try:
        return float(val)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"'{field_name}' must be a valid number.") from exc


def _resolve_ws(
    request: Request,
    principal: Principal = Depends(get_principal),  # noqa: B008
    x_workspace_id: str | None = Header(default=None),
) -> str:
    from .auth import enforce_workspace_access

    ws_id = x_workspace_id or request.app.state.settings.default_workspace_id
    return enforce_workspace_access(principal, ws_id)


def _format_answer_text(result: dict[str, Any]) -> str:
    """Build safe, user-facing assistant text from a RAD ask pipeline result."""
    summary = str(result.get("response_summary") or "").strip()
    if summary:
        return summary
    direct = str(result.get("direct_reply") or "").strip()
    if direct:
        return direct
    clar = str(result.get("clarifying_question") or "").strip()
    if clar:
        opts = result.get("clarifying_options") or []
        if opts:
            return f"{clar}\nOptions: {', '.join(str(o) for o in opts)}"
        return clar
    rows = result.get("rows") or []
    cols = result.get("columns") or []
    if rows and cols:
        return f"Query completed and returned {len(rows)} row(s) across columns: {', '.join(str(c) for c in cols)}."
    return "No matching records were found."


def _safe_usage(result: dict[str, Any]) -> dict[str, int] | None:
    """Only emit usage counts when actually measured (never invent values)."""
    measured = result.get("tokens_measured")
    if measured is True:
        pt = int(result.get("input_tokens") or 0)
        ct = int(result.get("output_tokens") or 0)
        return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}
    return None


def _v1_error_response(request_id: str, exc: UDBError) -> JSONResponse:
    headers: dict[str, str] = {"X-Request-Id": request_id}
    if exc.status_code == 429 and exc.details.get("retry_after"):
        headers["Retry-After"] = str(exc.details["retry_after"])
    return JSONResponse(
        status_code=exc.status_code,
        headers=headers,
        content={
            "request_id": request_id,
            "error": {
                "code": exc.code,
                "message": exc.message,
            },
        },
    )


def build_project_routers(
    *,
    require_store_for_source: Callable[[Any, str, str], tuple[DataSource, Any]],
    list_sources_raw: Callable[[Any, str], list[DataSource]],
    get_global_ai_manager: Callable[[Request], Any],
    run_ask_pipeline: Callable[..., dict[str, Any]],
    get_ai_memory: Callable[[Request], Any],
) -> tuple[APIRouter, APIRouter]:
    """Create ``(admin_router, runtime_router)`` wired to the existing RAD engine."""
    admin = APIRouter(prefix="/api/v1", tags=["projects-admin"])
    runtime = APIRouter(prefix="/v1", tags=["projects-runtime"])

    def _enrich_project(request: Request, proj: dict[str, Any], sources_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
        keys = request.app.state.project_keys.list_for_project(proj["id"])
        perms = request.app.state.project_perms.list_for_project(proj["id"])
        ai_cfg = request.app.state.project_ai.get(proj["id"])
        global_ai_state = get_global_ai_manager(request).public_state()
        last_map = request.app.state.project_logs.last_request_map([proj["id"]])

        src = sources_by_id.get(proj.get("source_id") or "")
        snap_valid = False
        if src and proj.get("active_snapshot_id"):
            try:
                _s, store = require_store_for_source(
                    request.app.state.container, proj["workspace_id"], src["id"]
                )
                snap = store.snapshots.get(proj["workspace_id"], proj["active_snapshot_id"], include_objects=False)
                snap_valid = snap is not None and snap.source_id == src["id"]
            except Exception:
                snap_valid = False

        readiness = check_project_readiness(
            project=proj,
            source_exists=src is not None,
            snapshot_valid=snap_valid,
            permissions=perms,
            ai_cfg=ai_cfg,
            global_ai_state=global_ai_state,
            api_keys=keys,
        )
        active_keys = [k for k in keys if k["status"] == "active"]
        if active_keys:
            key_status = "active"
        elif any(k["status"] == "expired" for k in keys):
            key_status = "expired"
        elif any(k["status"] == "revoked" for k in keys):
            key_status = "revoked"
        else:
            key_status = "not_created"

        out = dict(proj)
        out["source_name"] = src["name"] if src else None
        out["source_provider"] = src["provider"] if src else None
        out["ai_provider"] = readiness["ai_provider"]
        out["ai_model"] = readiness["ai_model"]
        out["ai_mode"] = readiness["ai_mode"]
        out["key_status"] = key_status
        out["active_key_count"] = len(active_keys)
        out["allowed_table_count"] = readiness["allowed_table_count"]
        out["last_request_at"] = last_map.get(proj["id"])
        out["readiness"] = readiness
        return out

    def _get_snapshot_tables(request: Request, ws_id: str, source_id: str, snapshot_id: str) -> dict[str, set[str]]:
        src, store = require_store_for_source(request.app.state.container, ws_id, source_id)
        snap = store.snapshots.get(ws_id, snapshot_id, include_objects=True)
        if snap is None or snap.source_id != src.id:
            raise ValidationError(
                f"Snapshot '{snapshot_id}' does not belong to source '{source_id}'."
            )
        return {obj.name.lower(): {c.name.lower() for c in obj.columns} for obj in snap.objects}

    # ── Admin: Project CRUD & Lifecycle ──────────────────────────────────

    @admin.get("/projects")
    def list_projects(
        request: Request,
        status: str | None = Query(default=None),
        source_id: str | None = Query(default=None),
        ai_provider: str | None = Query(default=None),
        key_status: str | None = Query(default=None),
        search: str | None = Query(default=None),
        include_archived: bool = Query(default=False),
        ws_id: str = Depends(_resolve_ws),
    ) -> list[dict[str, Any]]:
        sources_by_id = {
            s.id: s.model_dump(mode="json")
            for s in list_sources_raw(request.app.state.container, ws_id)
        }
        items = request.app.state.projects.list(
            workspace_id=ws_id,
            status=status,
            source_id=source_id,
            search=search,
            include_archived=include_archived,
        )
        enriched = [_enrich_project(request, p, sources_by_id) for p in items]
        if ai_provider:
            ap = ai_provider.strip().lower()
            enriched = [p for p in enriched if str(p.get("ai_provider") or "").lower() == ap]
        if key_status:
            ks = key_status.strip().lower()
            enriched = [p for p in enriched if str(p.get("key_status") or "").lower() == ks]
        return enriched

    @admin.post("/projects", status_code=201)
    def create_project(
        payload: dict[str, Any],
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        source_id = str(payload.get("source_id") or "").strip() or None
        active_snapshot_id = str(payload.get("active_snapshot_id") or "").strip() or None

        if source_id:
            src, store = require_store_for_source(request.app.state.container, ws_id, source_id)
            if active_snapshot_id:
                snap = store.snapshots.get(ws_id, active_snapshot_id, include_objects=False)
                if snap is None or snap.source_id != src.id:
                    raise ValidationError("Snapshot does not belong to the selected source.")
            elif src.active_snapshot_id:
                active_snapshot_id = src.active_snapshot_id
        elif active_snapshot_id:
            raise ValidationError("Cannot set active_snapshot_id without source_id.")

        proj = request.app.state.projects.create(
            workspace_id=ws_id,
            name=name,
            description=str(payload.get("description") or ""),
            external_ref=payload.get("external_ref"),
            tenant_id=payload.get("tenant_id"),
            source_id=source_id,
            active_snapshot_id=active_snapshot_id,
            inherit_global_ai=bool(payload.get("inherit_global_ai", True)),
            trust_mode=str(payload.get("trust_mode") or "shared_project"),
            max_rows=_parse_int_field(payload.get("max_rows") or 200, "max_rows"),
            rate_limit_rpm=_parse_int_field(
                payload.get("rate_limit_rpm") or request.app.state.settings.project_default_rpm,
                "rate_limit_rpm",
            ),
            expose_sql=bool(payload.get("expose_sql", False)),
            allow_system_catalogs=bool(payload.get("allow_system_catalogs", False)),
            status="draft",
        )
        request.app.state.project_audit.record(
            action="project.created",
            actor=principal.user_id,
            project_id=proj["id"],
            details={"name": proj["name"], "source_id": source_id},
        )
        sources_by_id = {
            s.id: s.model_dump(mode="json")
            for s in list_sources_raw(request.app.state.container, ws_id)
        }
        return _enrich_project(request, proj, sources_by_id)

    @admin.get("/projects/summary")
    def projects_summary(
        request: Request,
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        """Aggregate dashboard KPIs for the Projects Dashboard section."""
        sources_by_id = {
            s.id: s.model_dump(mode="json")
            for s in list_sources_raw(request.app.state.container, ws_id)
        }
        projects = request.app.state.projects.list(workspace_id=ws_id, include_archived=True)
        enriched = [_enrich_project(request, p, sources_by_id) for p in projects]
        status_counts = {"active": 0, "draft": 0, "paused": 0, "archived": 0, "deletion_pending": 0}
        ready_count = 0
        active_keys_total = 0
        for p in enriched:
            st = str(p.get("status") or "draft")
            if st in status_counts:
                status_counts[st] += 1
            if (p.get("readiness") or {}).get("overall_ready"):
                ready_count += 1
            active_keys_total += int(p.get("active_key_count") or 0)
        ws_pids = {p["id"] for p in enriched}
        recent = [
            r
            for r in request.app.state.project_logs.list_requests(limit=200)
            if r.get("project_id") in ws_pids
        ]
        err_count = sum(1 for r in recent if int(r.get("status_code") or 0) >= 400)
        avg_ms = (
            round(sum(float(r.get("duration_ms") or 0.0) for r in recent) / len(recent), 1)
            if recent
            else 0.0
        )
        return {
            "total_projects": len(enriched),
            "status_counts": status_counts,
            "ready_projects": ready_count,
            "active_keys_total": active_keys_total,
            "recent_requests_count": len(recent),
            "error_count": err_count,
            "error_rate_pct": round((err_count / len(recent)) * 100.0, 1) if recent else 0.0,
            "avg_latency_ms": avg_ms,
        }

    @admin.get("/projects/{project_id}")
    def get_project(
        project_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None or proj["status"] == "deleted":
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        sources_by_id = {
            s.id: s.model_dump(mode="json")
            for s in list_sources_raw(request.app.state.container, ws_id)
        }
        out = _enrich_project(request, proj, sources_by_id)
        out["permissions"] = request.app.state.project_perms.list_for_project(project_id)
        out["role_policies"] = request.app.state.project_perms.list_role_policies(project_id)
        ai_cfg = request.app.state.project_ai.get(project_id)
        if ai_cfg is not None:
            ai_cfg = {k: v for k, v in ai_cfg.items() if k != "secret_vault_key"}
        out["ai_config"] = ai_cfg
        out["api_keys"] = request.app.state.project_keys.list_for_project(project_id)
        return out

    @admin.patch("/projects/{project_id}")
    def update_project(
        project_id: str,
        payload: dict[str, Any],
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None or proj["status"] == "deleted":
            raise NotFoundError("Project not found.", details={"project_id": project_id})

        updates: dict[str, Any] = {}
        for field in (
            "name",
            "description",
            "external_ref",
            "tenant_id",
            "inherit_global_ai",
            "trust_mode",
            "max_rows",
            "rate_limit_rpm",
            "expose_sql",
            "allow_system_catalogs",
        ):
            if field in payload:
                updates[field] = payload[field]

        eff_source_id = proj.get("source_id")
        if "source_id" in payload:
            new_src_id = str(payload.get("source_id") or "").strip() or None
            if new_src_id:
                src, store = require_store_for_source(request.app.state.container, ws_id, new_src_id)
                updates["source_id"] = src.id
                eff_source_id = src.id
                if "active_snapshot_id" not in payload and src.active_snapshot_id:
                    updates["active_snapshot_id"] = src.active_snapshot_id
            else:
                updates["source_id"] = None
                updates["active_snapshot_id"] = None
                eff_source_id = None

        if "active_snapshot_id" in payload:
            snap_id = str(payload.get("active_snapshot_id") or "").strip() or None
            if snap_id:
                if not eff_source_id:
                    raise ValidationError("Cannot bind active_snapshot_id without a source_id.")
                src, store = require_store_for_source(request.app.state.container, ws_id, eff_source_id)
                snap = store.snapshots.get(ws_id, snap_id, include_objects=False)
                if snap is None or snap.source_id != src.id:
                    raise ValidationError("Snapshot does not belong to the project's source.")
            updates["active_snapshot_id"] = snap_id

        if "user_signing_secret" in payload:
            raw_sig_secret = str(payload.get("user_signing_secret") or "").strip()
            if raw_sig_secret:
                vault: SecretVault = request.app.state.secret_vault
                vkey = f"project_sig:{project_id}"
                vault.set_secret(vkey, raw_sig_secret)
                updates["user_signing_secret_vault_key"] = vkey
            else:
                updates["user_signing_secret_vault_key"] = None

        if updates:
            updates["bump_policy_version"] = True
            proj = request.app.state.projects.update(project_id, workspace_id=ws_id, **updates)
            request.app.state.project_audit.record(
                action="project.updated",
                actor=principal.user_id,
                project_id=project_id,
                details={"fields": sorted(k for k in updates if k != "user_signing_secret_vault_key")},
            )
        sources_by_id = {
            s.id: s.model_dump(mode="json")
            for s in list_sources_raw(request.app.state.container, ws_id)
        }
        return _enrich_project(request, proj, sources_by_id)

    @admin.post("/projects/{project_id}/status")
    def change_project_status(
        project_id: str,
        payload: dict[str, Any],
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        action = str(payload.get("action") or "").strip().lower()
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None or proj["status"] == "deleted":
            raise NotFoundError("Project not found.", details={"project_id": project_id})

        revoked_keys = 0
        if action in ("activate", "resume"):
            sources_by_id = {
                s.id: s.model_dump(mode="json")
                for s in list_sources_raw(request.app.state.container, ws_id)
            }
            enriched = _enrich_project(request, proj, sources_by_id)
            if action == "activate" and not (
                enriched["readiness"]["source_ready"]
                and enriched["readiness"]["catalog_ready"]
                and enriched["readiness"]["permissions_ready"]
                and enriched["readiness"]["ai_ready"]
            ):
                raise ValidationError(
                    "Project is not ready to activate. Complete source, snapshot, allowed tables, and AI setup first.",
                    details={"missing_steps": enriched["readiness"]["missing_steps"]},
                )
            proj = request.app.state.projects.update(project_id, workspace_id=ws_id, status="active")
        elif action == "pause":
            proj = request.app.state.projects.update(project_id, workspace_id=ws_id, status="paused")
        elif action == "archive":
            revoked_keys = request.app.state.project_keys.revoke_all_for_project(project_id)
            proj = request.app.state.projects.update(
                project_id,
                workspace_id=ws_id,
                status="archived",
                archived_at=datetime.now(UTC),
            )
            request.app.state.project_ai_pool.invalidate(project_id)
        elif action == "request-delete":
            revoked_keys = request.app.state.project_keys.revoke_all_for_project(project_id)
            proj = request.app.state.projects.update(
                project_id, workspace_id=ws_id, status="deletion_pending"
            )
            request.app.state.project_ai_pool.invalidate(project_id)
        else:
            raise ValidationError(
                "Invalid action. Use: activate, pause, resume, archive, or request-delete."
            )

        request.app.state.project_audit.record(
            action=f"project.{action}",
            actor=principal.user_id,
            project_id=project_id,
            details={"new_status": proj["status"], "revoked_keys": revoked_keys},
        )
        return {"project": proj, "revoked_keys": revoked_keys}

    @admin.delete("/projects/{project_id}")
    def permanent_delete_project(
        project_id: str,
        request: Request,
        confirm: bool = Query(default=False),
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        """Permanently remove RAD-owned project records (NEVER modifies external DB)."""
        if not confirm:
            raise ValidationError("Pass ?confirm=true to permanently delete this project.")
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})

        # Clean up in-memory sessions scoped to this project
        mem = get_ai_memory(request)
        sess_pairs = request.app.state.project_sessions.list_internal_ids_for_project(project_id)
        for src_id, internal_sid in sess_pairs:
            mem.clear_session(ws_id, src_id, internal_sid)

        # Clean up vaulted secrets owned by this project
        vault: SecretVault = request.app.state.secret_vault
        ai_cfg = request.app.state.project_ai.get(project_id)
        if ai_cfg and ai_cfg.get("secret_vault_key"):
            vault.delete_secret(str(ai_cfg["secret_vault_key"]))
        proj_row = request.app.state.projects.get_row(project_id, workspace_id=ws_id)
        if proj_row and proj_row.user_signing_secret_vault_key:
            vault.delete_secret(proj_row.user_signing_secret_vault_key)

        request.app.state.project_ai_pool.invalidate(project_id)
        request.app.state.project_keys.revoke_all_for_project(project_id)
        deleted = request.app.state.projects.permanent_delete(project_id, workspace_id=ws_id)
        request.app.state.project_audit.record(
            action="project.deleted",
            actor=principal.user_id,
            project_id=project_id,
            details={"name": proj["name"], "external_db_touched": False},
        )
        return {"deleted": deleted, "project_id": project_id, "external_db_touched": False}

    @admin.get("/projects/{project_id}/readiness")
    def project_readiness(
        project_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None or proj["status"] == "deleted":
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        sources_by_id = {
            s.id: s.model_dump(mode="json")
            for s in list_sources_raw(request.app.state.container, ws_id)
        }
        return _enrich_project(request, proj, sources_by_id)["readiness"]

    # ── Admin: Permissions & Role Policies ───────────────────────────────

    @admin.get("/projects/{project_id}/permissions")
    def get_project_permissions(
        project_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        return {
            "project_id": project_id,
            "tables": request.app.state.project_perms.list_for_project(project_id),
            "roles": request.app.state.project_perms.list_role_policies(project_id),
        }

    @admin.put("/projects/{project_id}/permissions")
    def update_project_permissions(
        project_id: str,
        payload: dict[str, Any],
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        entries = payload.get("tables")
        if not isinstance(entries, list):
            raise ValidationError("'tables' must be a list of permission entries.")

        # Validate table/column names against active snapshot when bound
        if proj.get("source_id") and proj.get("active_snapshot_id"):
            snap_tables = _get_snapshot_tables(
                request, ws_id, proj["source_id"], proj["active_snapshot_id"]
            )
            for item in entries:
                tname = str(item.get("table_name") or "").strip().lower()
                if not tname:
                    continue
                if tname not in snap_tables:
                    raise ValidationError(
                        f"Table '{tname}' does not exist in active snapshot '{proj['active_snapshot_id']}'."
                    )
                for col in item.get("blocked_columns") or []:
                    cn = str(col).strip().lower()
                    if cn and cn not in snap_tables[tname]:
                        raise ValidationError(
                            f"Column '{tname}.{cn}' does not exist in active snapshot."
                        )

        saved = request.app.state.project_perms.replace_permissions(
            project_id, entries, approved_by=principal.user_id
        )
        request.app.state.project_audit.record(
            action="project.permissions_updated",
            actor=principal.user_id,
            project_id=project_id,
            details={"allowed_tables": sum(1 for p in saved if p["is_allowed"])},
        )
        return {"project_id": project_id, "tables": saved}

    @admin.put("/projects/{project_id}/roles/{role_name}")
    def upsert_role_policy(
        project_id: str,
        role_name: str,
        payload: dict[str, Any],
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        saved = request.app.state.project_perms.upsert_role_policy(
            project_id,
            external_role=role_name,
            allowed_tables=list(payload.get("allowed_tables") or []),
            blocked_columns=payload.get("blocked_columns"),
            max_rows=payload.get("max_rows"),
        )
        request.app.state.project_audit.record(
            action="project.role_policy_updated",
            actor=principal.user_id,
            project_id=project_id,
            details={"role": saved["external_role"]},
        )
        return saved

    @admin.delete("/projects/{project_id}/roles/{role_name}")
    def delete_role_policy(
        project_id: str,
        role_name: str,
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        ok = request.app.state.project_perms.delete_role_policy(project_id, role_name)
        if ok:
            request.app.state.project_audit.record(
                action="project.role_policy_deleted",
                actor=principal.user_id,
                project_id=project_id,
                details={"role": role_name.strip().lower()},
            )
        return {"deleted": ok, "role": role_name}

    # ── Admin: Project AI Configuration ──────────────────────────────────

    @admin.get("/projects/{project_id}/ai-config")
    def get_project_ai_config(
        project_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        ai_cfg = request.app.state.project_ai.get(project_id)
        if ai_cfg is not None:
            ai_cfg = {k: v for k, v in ai_cfg.items() if k != "secret_vault_key"}
        return {
            "project_id": project_id,
            "inherit_global_ai": proj["inherit_global_ai"],
            "project_config": ai_cfg,
            "global_config": get_global_ai_manager(request).public_state(),
        }

    @admin.put("/projects/{project_id}/ai-config")
    def update_project_ai_config(
        project_id: str,
        payload: dict[str, Any],
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        inherit_global = bool(payload.get("inherit_global_ai", True))
        if inherit_global:
            proj = request.app.state.projects.update(
                project_id, workspace_id=ws_id, inherit_global_ai=True
            )
            request.app.state.project_ai_pool.invalidate(project_id)
            request.app.state.project_audit.record(
                action="project.ai_config_updated",
                actor=principal.user_id,
                project_id=project_id,
                details={"mode": "inherit_global"},
            )
            return {
                "project_id": project_id,
                "inherit_global_ai": True,
                "global_config": get_global_ai_manager(request).public_state(),
            }

        from rad_sdb.agent.providers import PRESET_MAP, _validate_ai_base_url

        provider = str(payload.get("provider") or "builtin").strip().lower()
        preset = PRESET_MAP.get(provider)
        if preset is None:
            raise ValidationError(f"Unsupported AI provider '{provider}'.")
        model = str(payload.get("model") or preset.default_model).strip()
        base_url = str(payload.get("base_url") or preset.default_base_url).strip()
        if base_url:
            try:
                base_url = _validate_ai_base_url(base_url, provider=provider)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc

        vault: SecretVault = request.app.state.secret_vault
        old_ai_cfg = request.app.state.project_ai.get(project_id)
        vault_key: str | None = None
        raw_api_key = str(payload.get("api_key") or "").strip()
        if raw_api_key:
            vault_key = f"project_ai:{project_id}:{provider}"
            vault.set_secret(vault_key, raw_api_key)
            if old_ai_cfg and old_ai_cfg.get("secret_vault_key") and old_ai_cfg["secret_vault_key"] != vault_key:
                vault.delete_secret(str(old_ai_cfg["secret_vault_key"]))
        elif payload.get("clear_api_key"):
            if old_ai_cfg and old_ai_cfg.get("secret_vault_key"):
                vault.delete_secret(str(old_ai_cfg["secret_vault_key"]))
            vault_key = ""

        saved = request.app.state.project_ai.upsert(
            project_id,
            provider=provider,
            model=model,
            base_url=base_url,
            secret_ref_uri=str(payload.get("secret_ref_uri") or "none://"),
            secret_vault_key=(None if vault_key is None else (vault_key or None)),
            temperature=_parse_float_field(payload.get("temperature") or 0.0, "temperature"),
            max_rows=_parse_int_field(payload.get("max_rows") or proj.get("max_rows") or 200, "max_rows"),
        )
        request.app.state.projects.update(
            project_id, workspace_id=ws_id, inherit_global_ai=False
        )
        request.app.state.project_ai_pool.invalidate(project_id)
        request.app.state.project_audit.record(
            action="project.ai_config_updated",
            actor=principal.user_id,
            project_id=project_id,
            details={"mode": "project", "provider": provider, "model": model},
        )
        public_saved = {k: v for k, v in saved.items() if k != "secret_vault_key"}
        return {"project_id": project_id, "inherit_global_ai": False, "project_config": public_saved}

    @admin.delete("/projects/{project_id}/ai-config")
    def delete_project_ai_config(
        project_id: str,
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        """Remove a project-specific AI config and its vaulted key, reverting to global inherit."""
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        removed = request.app.state.project_ai.delete(project_id)
        if removed and removed.get("secret_vault_key"):
            request.app.state.secret_vault.delete_secret(str(removed["secret_vault_key"]))
        request.app.state.project_ai_pool.invalidate(project_id)
        request.app.state.project_audit.record(
            action="project.ai_config_deleted",
            actor=principal.user_id,
            project_id=project_id,
            details={"provider": removed["provider"]} if removed else {},
        )
        return {
            "deleted": removed is not None,
            "project_id": project_id,
            "inherit_global_ai": True,
        }

    @admin.post("/projects/{project_id}/ai-config/test")
    def test_project_ai_config(
        project_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        ai_cfg = request.app.state.project_ai.get(project_id)
        pool: ProjectAIManagerPool = request.app.state.project_ai_pool
        mgr = pool.resolve(
            project=proj, ai_cfg=ai_cfg, global_manager=get_global_ai_manager(request)
        )
        return mgr.test_active()

    @admin.post("/projects/{project_id}/ai-config/models")
    def list_project_ai_models(
        project_id: str,
        payload: dict[str, Any],
        request: Request,
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        """Fetch live models for a provider inside the project AI Model wizard."""
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        provider = str(payload.get("provider") or "builtin").strip().lower()
        base_url = str(payload.get("base_url") or "").strip() or None
        raw_key = str(payload.get("api_key") or "").strip() or None
        if not raw_key:
            ai_cfg = request.app.state.project_ai.get(project_id)
            if ai_cfg and ai_cfg.get("provider") == provider and ai_cfg.get("secret_vault_key"):
                raw_key = request.app.state.secret_vault.get_secret(str(ai_cfg["secret_vault_key"]))
        try:
            return get_global_ai_manager(request).list_models(
                provider=provider,
                base_url=base_url,
                secret_ref_uri=payload.get("secret_ref_uri"),
                runtime_api_key=raw_key,
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    # ── Admin: Project API Keys ──────────────────────────────────────────

    @admin.get("/projects/{project_id}/api-keys")
    def list_project_api_keys(
        project_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_ws),
    ) -> list[dict[str, Any]]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        return request.app.state.project_keys.list_for_project(project_id)

    @admin.post("/projects/{project_id}/api-keys", status_code=201)
    def create_project_api_key(
        project_id: str,
        payload: dict[str, Any],
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None or proj["status"] == "deleted":
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        pepper: bytes = request.app.state.api_key_pepper
        raw_key, key_prefix, key_hash = generate_project_api_key(pepper)
        expires_at: datetime | None = None
        if payload.get("expires_in_days"):
            days = max(1, min(_parse_int_field(payload["expires_in_days"], "expires_in_days"), 3650))
            expires_at = datetime.now(UTC) + timedelta(days=days)
        rec = request.app.state.project_keys.create(
            project_id=project_id,
            name=str(payload.get("name") or "default"),
            key_prefix=key_prefix,
            key_hash=key_hash,
            scopes=payload.get("scopes") or ["chat"],
            rate_limit_rpm=payload.get("rate_limit_rpm"),
            expires_at=expires_at,
            created_by=principal.user_id,
        )
        request.app.state.project_audit.record(
            action="api_key.created",
            actor=principal.user_id,
            project_id=project_id,
            details={"key_id": rec["id"], "key_prefix": key_prefix},
        )
        # Return raw_key ONCE — never persisted or returned again
        return {"api_key": rec, "secret": raw_key, "shown_once": True}

    @admin.post("/projects/{project_id}/api-keys/{key_id}/revoke")
    def revoke_project_api_key(
        project_id: str,
        key_id: str,
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        rec = request.app.state.project_keys.revoke(project_id, key_id)
        request.app.state.project_audit.record(
            action="api_key.revoked",
            actor=principal.user_id,
            project_id=project_id,
            details={"key_id": key_id, "key_prefix": rec["key_prefix"]},
        )
        return rec

    @admin.post("/projects/{project_id}/api-keys/{key_id}/rotate", status_code=201)
    def rotate_project_api_key(
        project_id: str,
        key_id: str,
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        old_key = request.app.state.project_keys.get(project_id, key_id)
        if old_key is None:
            raise NotFoundError("API key not found.", details={"key_id": key_id})
        revoked = request.app.state.project_keys.revoke(project_id, key_id)
        pepper: bytes = request.app.state.api_key_pepper
        raw_key, key_prefix, key_hash = generate_project_api_key(pepper)
        new_rec = request.app.state.project_keys.create(
            project_id=project_id,
            name=old_key["name"],
            key_prefix=key_prefix,
            key_hash=key_hash,
            scopes=old_key["scopes"],
            rate_limit_rpm=old_key["rate_limit_rpm"],
            created_by=principal.user_id,
        )
        request.app.state.project_audit.record(
            action="api_key.rotated",
            actor=principal.user_id,
            project_id=project_id,
            details={"revoked_key_id": key_id, "new_key_id": new_rec["id"]},
        )
        return {"revoked": revoked, "api_key": new_rec, "secret": raw_key, "shown_once": True}

    @admin.patch("/projects/{project_id}/api-keys/{key_id}")
    def update_project_api_key(
        project_id: str,
        key_id: str,
        payload: dict[str, Any],
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        """Rename or edit non-secret metadata (label, RPM, scopes) for a project API key."""
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        clear_rpm = "rate_limit_rpm" in payload and payload["rate_limit_rpm"] in (None, "")
        rpm_val = (
            None
            if clear_rpm or "rate_limit_rpm" not in payload
            else _parse_int_field(payload["rate_limit_rpm"], "rate_limit_rpm")
        )
        rec = request.app.state.project_keys.update_metadata(
            project_id,
            key_id,
            name=payload.get("name") if "name" in payload else None,
            rate_limit_rpm=rpm_val,
            clear_rate_limit=clear_rpm,
            scopes=payload.get("scopes") if "scopes" in payload else None,
        )
        request.app.state.project_audit.record(
            action="api_key.updated",
            actor=principal.user_id,
            project_id=project_id,
            details={"key_id": key_id, "name": rec["name"], "rate_limit_rpm": rec["rate_limit_rpm"]},
        )
        return rec

    @admin.delete("/projects/{project_id}/api-keys/{key_id}")
    def delete_project_api_key(
        project_id: str,
        key_id: str,
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        """Permanently delete a project API key record (immediately invalidates any caller)."""
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        deleted = request.app.state.project_keys.delete(project_id, key_id)
        request.app.state.project_audit.record(
            action="api_key.deleted",
            actor=principal.user_id,
            project_id=project_id,
            details={"key_id": key_id, "key_prefix": deleted["key_prefix"], "name": deleted["name"]},
        )
        return {"deleted": True, "api_key": deleted}

    # ── Admin: Logs, Audit, Test Chat & Integrations Overview ────────────

    @admin.get("/projects/{project_id}/requests")
    def project_requests(
        project_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        ws_id: str = Depends(_resolve_ws),
    ) -> list[dict[str, Any]]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        return request.app.state.project_logs.list_requests(project_id=project_id, limit=limit)

    @admin.get("/projects/{project_id}/audit")
    def project_audit(
        project_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        ws_id: str = Depends(_resolve_ws),
    ) -> list[dict[str, Any]]:
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        return request.app.state.project_audit.list(project_id=project_id, limit=limit)

    @admin.post("/projects/{project_id}/test-chat")
    def admin_project_test_chat(
        project_id: str,
        payload: dict[str, Any],
        request: Request,
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        """Run a multi-turn diagnostic test question against the project's actual source, policy & AI."""
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None or proj["status"] == "deleted":
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        question = str(payload.get("question") or "").strip()
        if not question:
            raise ValidationError("Question must not be empty.")
        if not proj.get("source_id") or not proj.get("active_snapshot_id"):
            raise CatalogNotReadyError("Project has no active source or metadata snapshot.")

        sim_role_raw = str(payload.get("simulate_role") or "").strip().lower()
        sim_role = sim_role_raw or None
        ext_sess_id = str(payload.get("session_id") or "admin_test").strip()[:128] or "admin_test"

        perms = request.app.state.project_perms.list_for_project(project_id)
        roles = request.app.state.project_perms.list_role_policies(project_id)
        sql_policy = build_effective_sql_policy(
            project=proj, permissions=perms, role_policies=roles, external_role=sim_role
        )
        ai_cfg = request.app.state.project_ai.get(project_id)
        ai_mgr = request.app.state.project_ai_pool.resolve(
            project=proj, ai_cfg=ai_cfg, global_manager=get_global_ai_manager(request)
        )
        req_id = getattr(request.state, "request_id", new_id("req"))
        sess = request.app.state.project_sessions.get_or_create(
            project_id=project_id,
            external_user_id="_admin_test",
            external_session_id=ext_sess_id,
            source_id=proj["source_id"],
            snapshot_id=proj["active_snapshot_id"],
        )
        req_max_rows = (
            _parse_int_field(payload["max_rows"], "max_rows")
            if payload.get("max_rows")
            else sql_policy.max_rows
        )
        eff_max_rows = max(1, min(req_max_rows, sql_policy.max_rows, 500))
        ask_payload: dict[str, Any] = {
            "question": question,
            "snapshot_id": proj["active_snapshot_id"],
            "max_rows": eff_max_rows,
        }
        if payload.get("max_context_tables"):
            ask_payload["max_context_tables"] = max(
                1, min(_parse_int_field(payload["max_context_tables"], "max_context_tables"), 30)
            )

        pctx = ProjectRuntimeContext(
            project_id=project_id,
            workspace_id=ws_id,
            source_id=proj["source_id"],
            snapshot_id=proj["active_snapshot_id"],
            sql_policy=sql_policy,
            ai_manager=ai_mgr,
            external_user_id="_admin_test",
            external_role=sim_role,
            internal_session_id=sess["internal_session_id"],
            expose_sql=bool(proj.get("expose_sql", False)),
            max_rows=eff_max_rows,
            request_id=req_id,
            cache_scope=f"{project_id}:{proj['active_snapshot_id']}:{proj['policy_version']}:{sim_role or '_all'}",
        )
        res = run_ask_pipeline(
            request=request,
            ws_id=ws_id,
            source_id=proj["source_id"],
            payload=ask_payload,
            project_ctx=pctx,
        )
        preview_cols = list(res.get("columns") or [])
        preview_rows = list(res.get("rows") or [])[:50]
        val = res.get("validation") or {}
        # Safe diagnostic view (never expose secrets, credentials, or internal prompts)
        return {
            "request_id": req_id,
            "session_id": ext_sess_id,
            "simulate_role": sim_role,
            "ok": not bool(res.get("error")),
            "answer": _format_answer_text(res),
            "normalized_question": res.get("normalized_question") or question,
            "columns": preview_cols,
            "rows": preview_rows,
            "row_count": res.get("row_count", len(preview_rows)),
            "provider_used": res.get("provider_used"),
            "model_used": res.get("model_used"),
            "duration_ms": res.get("duration_ms"),
            "pinned_snapshot_id": res.get("pinned_snapshot_id"),
            "tables_sent_to_ai": res.get("tables_sent_to_ai"),
            "tables_in_snapshot": res.get("tables_in_snapshot"),
            "input_tokens": res.get("input_tokens", 0),
            "output_tokens": res.get("output_tokens", 0),
            "tokens_per_sec": res.get("tokens_per_sec", 0.0),
            "tokens_saved_pct": res.get("tokens_saved_pct", 0.0),
            "estimated_prompt_tokens": res.get("estimated_prompt_tokens", 0),
            "structured_output": res.get("structured_output") or {},
            "allowed_tables": sorted(sql_policy.allowed_tables),
            "validation_valid": val.get("valid") if val else None,
            "ast_checks": list(val.get("ast_checks") or []) if val else [],
            "reasoning_steps": list(res.get("reasoning_steps") or [])[:12],
            "sql_preview": (res.get("sql") or "") if proj.get("expose_sql") else None,
            "error": res.get("error"),
        }

    @admin.get("/projects/{project_id}/test-chat/history")
    def get_admin_project_test_chat_history(
        project_id: str,
        request: Request,
        session_id: str = Query(default="admin_test"),
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        """Return persisted Workspace Live Chat turns from the source DB (survives refreshes & restarts)."""
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        sess_map = request.app.state.project_sessions.find_owned(
            project_id=project_id,
            external_user_id="_admin_test",
            external_session_id=session_id.strip() or "admin_test",
        )
        if sess_map is None or not proj.get("source_id"):
            return {"project_id": project_id, "session_id": session_id, "turns": []}
        try:
            _src, store = require_store_for_source(
                request.app.state.container, ws_id, proj["source_id"]
            )
            if not hasattr(store, "get_chat_session_turns"):
                return {"project_id": project_id, "session_id": session_id, "turns": []}
            raw_turns = store.get_chat_session_turns(ws_id, sess_map["internal_session_id"])
        except Exception:
            return {"project_id": project_id, "session_id": session_id, "turns": []}
        expose_sql = bool(proj.get("expose_sql", False))
        turns = [
            {
                "id": t.get("id"),
                "question": t.get("question", ""),
                "normalized_question": t.get("normalized_question") or t.get("question", ""),
                "answer": t.get("response_summary", ""),
                "sql_preview": (t.get("sql") or "") if expose_sql else None,
                "provider_used": t.get("provider_used", "builtin"),
                "model_used": t.get("model_used", ""),
                "pinned_snapshot_id": t.get("snapshot_id", ""),
                "input_tokens": t.get("input_tokens", 0),
                "output_tokens": t.get("output_tokens", 0),
                "tokens_per_sec": t.get("tokens_per_sec", 0.0),
                "duration_ms": t.get("duration_ms", 0.0),
                "tokens_saved_pct": t.get("tokens_saved_pct", 0.0),
                "reasoning_steps": list(t.get("reasoning_steps") or []),
                "structured_output": dict(t.get("structured_output") or {}),
                "columns": [],
                "rows": [],
                "row_count": 0,
                "validation_valid": True,
                "ast_checks": [],
                "ok": True,
                "created_at": t.get("created_at"),
            }
            for t in raw_turns
        ]
        return {"project_id": project_id, "session_id": session_id, "turns": turns}

    @admin.delete("/projects/{project_id}/test-chat/history")
    def clear_admin_project_test_chat(
        project_id: str,
        request: Request,
        session_id: str = Query(default="admin_test"),
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        """Clear ONLY the project's admin test-chat thread (leaves customer sessions untouched)."""
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        removed = request.app.state.project_sessions.delete_owned(
            project_id=project_id,
            external_user_id="_admin_test",
            external_session_id=session_id.strip() or "admin_test",
        )
        cleared_turns = 0
        if removed is not None:
            src_id, internal_sid = removed
            cleared_turns = get_ai_memory(request).clear_session(ws_id, src_id, internal_sid)
            try:
                _src, store = require_store_for_source(request.app.state.container, ws_id, src_id)
                if hasattr(store, "delete_chat_session"):
                    store.delete_chat_session(ws_id, internal_sid)
            except Exception:
                pass
        return {"cleared": True, "project_id": project_id, "cleared_turns": cleared_turns}

    @admin.get("/integrations/overview")
    def integrations_overview(
        request: Request,
        project_id: str | None = Query(default=None),
        status_code: int | None = Query(default=None),
        error_code: str | None = Query(default=None),
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        base_url = str(request.base_url).rstrip("/")
        sources_by_id = {
            s.id: s.model_dump(mode="json")
            for s in list_sources_raw(request.app.state.container, ws_id)
        }
        projects = request.app.state.projects.list(workspace_id=ws_id, include_archived=True)
        enriched = [_enrich_project(request, p, sources_by_id) for p in projects]
        ws_pids = {p["id"] for p in enriched}
        raw_logs = [
            r
            for r in request.app.state.project_logs.list_requests(
                project_id=project_id or None, limit=100
            )
            if r.get("project_id") in ws_pids
        ]
        if status_code is not None:
            raw_logs = [r for r in raw_logs if int(r.get("status_code") or 0) == int(status_code)]
        if error_code:
            ec = error_code.strip().upper()
            raw_logs = [r for r in raw_logs if str(r.get("error_code") or "").upper() == ec]
        ready_count = sum(1 for p in enriched if (p.get("readiness") or {}).get("overall_ready"))
        active_keys_total = sum(int(p.get("active_key_count") or 0) for p in enriched)
        avg_ms = (
            round(sum(float(r.get("duration_ms") or 0.0) for r in raw_logs) / len(raw_logs), 1)
            if raw_logs
            else 0.0
        )
        endpoints = [
            {
                "method": "POST",
                "path": "/v1/chat/completions",
                "auth": "Bearer rad_pk_...",
                "scope": "chat",
                "purpose": "Send a chat question (JSON or staged SSE stream: true). Project resolves strictly from API key.",
            },
            {
                "method": "GET",
                "path": "/v1/project/me",
                "auth": "Bearer rad_pk_...",
                "scope": "chat",
                "purpose": "Return authenticated project ID, name, status, and trust mode (non-secret).",
            },
            {
                "method": "GET",
                "path": "/v1/catalog/status",
                "auth": "Bearer rad_pk_...",
                "scope": "chat",
                "purpose": "Check active snapshot ID, allowed table count, readiness flag, and policy version.",
            },
            {
                "method": "GET",
                "path": "/healthz",
                "auth": "Public",
                "scope": "none",
                "purpose": "Service liveness probe for load balancers and uptime monitors.",
            },
        ]
        error_codes = [
            {"http": 401, "code": "INVALID_API_KEY", "meaning": "Missing, invalid, expired, or revoked project API key."},
            {"http": 403, "code": "PROJECT_PAUSED", "meaning": "Project is draft, paused, or archived and rejects runtime calls."},
            {"http": 403, "code": "USER_NOT_AUTHORIZED", "meaning": "Key lacks scope, HMAC signature invalid/replayed, or role denied."},
            {"http": 404, "code": "SESSION_NOT_FOUND", "meaning": "Referenced session does not exist or belongs to another project/user."},
            {"http": 409, "code": "CATALOG_NOT_READY", "meaning": "No valid active snapshot or zero approved tables configured."},
            {"http": 422, "code": "QUERY_REJECTED", "meaning": "Generated SQL blocked by read-only AST or table/column allowlist."},
            {"http": 429, "code": "RATE_LIMITED", "meaning": "Per-key, per-project, or per-user limit exceeded (check Retry-After)."},
            {"http": 503, "code": "SOURCE_UNAVAILABLE", "meaning": "Connected database source is unreachable or timed out."},
            {"http": 503, "code": "AI_PROVIDER_UNAVAILABLE", "meaning": "Configured AI provider returned an error or is offline."},
            {"http": 500, "code": "INTERNAL_ERROR", "meaning": "Unexpected safe failure; inspect logs with X-Request-Id."},
        ]
        return {
            "api_base_url": base_url,
            "api_version": "v1",
            "chat_endpoint": f"{base_url}/v1/chat/completions",
            "summary": {
                "total_projects": len(enriched),
                "ready_projects": ready_count,
                "active_keys_total": active_keys_total,
                "recent_requests_count": len(raw_logs),
                "avg_latency_ms": avg_ms,
            },
            "endpoints": endpoints,
            "error_codes": error_codes,
            "projects": enriched,
            "recent_requests": raw_logs[:50],
        }

    @admin.post("/integrations/{project_id}/test-public-api")
    def test_public_api_readiness(
        project_id: str,
        request: Request,
        payload: dict[str, Any] | None = None,
        ws_id: str = Depends(_resolve_ws),
    ) -> dict[str, Any]:
        """Safe readiness diagnostic verifying auth, project, catalog, AI, source, and optional sample question."""
        t0 = time.perf_counter()
        proj = request.app.state.projects.get(project_id, workspace_id=ws_id)
        if proj is None:
            raise NotFoundError("Project not found.", details={"project_id": project_id})
        sources_by_id = {
            s.id: s.model_dump(mode="json")
            for s in list_sources_raw(request.app.state.container, ws_id)
        }
        enriched = _enrich_project(request, proj, sources_by_id)
        r = enriched["readiness"]
        ai_ok = False
        if r["ai_ready"]:
            try:
                ai_cfg = request.app.state.project_ai.get(project_id)
                mgr = request.app.state.project_ai_pool.resolve(
                    project=proj, ai_cfg=ai_cfg, global_manager=get_global_ai_manager(request)
                )
                ai_ok = bool(mgr.test_active().get("ok"))
            except Exception:
                ai_ok = False
        src_ok = False
        if r["source_ready"] and proj.get("source_id"):
            try:
                src, _store = require_store_for_source(
                    request.app.state.container, ws_id, proj["source_id"]
                )
                from rad_sdb.apps.api.main import _spec_for_source

                conn = request.app.state.container.registry.create(_spec_for_source(src))
                try:
                    src_ok = bool(conn.test_connection().ok)
                finally:
                    conn.close()
            except Exception:
                src_ok = False
        overall_ok = bool(
            proj["status"] == "active"
            and r["api_key_ready"]
            and r["catalog_ready"]
            and r["permissions_ready"]
            and ai_ok
            and src_ok
        )
        sample_result: dict[str, Any] | None = None
        question = str((payload or {}).get("question") or "").strip()
        if question and r["catalog_ready"] and r["permissions_ready"] and r["source_ready"]:
            try:
                sample_result = admin_project_test_chat(
                    project_id,
                    {"question": question, "session_id": "integration_diag"},
                    request,
                    ws_id=ws_id,
                )
            except UDBError as exc:
                sample_result = {"ok": False, "error": exc.message}
            except Exception:
                logger.exception("integration_sample_test_failed", project_id=project_id)
                sample_result = {"ok": False, "error": "Diagnostic query failed safely; inspect server logs."}
        return {
            "project_id": project_id,
            "project_name": proj["name"],
            "project_status": proj["status"],
            "auth_ready": r["api_key_ready"],
            "project_resolved": True,
            "catalog_ready": r["catalog_ready"],
            "permissions_ready": r["permissions_ready"],
            "ai_provider_ready": ai_ok,
            "source_ready": src_ok,
            "overall_ready": overall_ok,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "sample_result": sample_result,
            "error_code": None if overall_ok else (
                "PROJECT_PAUSED" if proj["status"] != "active"
                else "CATALOG_NOT_READY" if not r["catalog_ready"]
                else "INVALID_API_KEY" if not r["api_key_ready"]
                else "AI_PROVIDER_UNAVAILABLE" if not ai_ok
                else "SOURCE_UNAVAILABLE" if not src_ok
                else "CONFIGURATION_INCOMPLETE"
            ),
        }

    # ── Public Runtime API (/v1/*) ───────────────────────────────────────

    @runtime.get("/project/me")
    def runtime_project_me(
        principal: ProjectPrincipal = Depends(get_project_read_principal),  # noqa: B008
    ) -> dict[str, Any]:
        p = principal.project
        return {
            "project_id": p["id"],
            "name": p["name"],
            "status": p["status"],
            "trust_mode": p["trust_mode"],
            "api_version": "v1",
            "key_prefix": principal.key_prefix,
        }

    @runtime.get("/catalog/status")
    def runtime_catalog_status(
        request: Request,
        principal: ProjectPrincipal = Depends(get_project_read_principal),  # noqa: B008
    ) -> dict[str, Any]:
        p = principal.project
        perms = request.app.state.project_perms.list_for_project(p["id"])
        allowed_count = sum(1 for item in perms if item.get("is_allowed"))
        ready = bool(p.get("source_id") and p.get("active_snapshot_id") and allowed_count > 0)
        return {
            "project_id": p["id"],
            "ready": ready,
            "active_snapshot_id": p.get("active_snapshot_id"),
            "allowed_table_count": allowed_count,
            "policy_version": p.get("policy_version", 1),
        }

    @runtime.post("/chat/completions")
    async def runtime_chat_completions(
        payload: dict[str, Any],
        request: Request,
        principal: ProjectPrincipal = Depends(get_project_principal),  # noqa: B008
    ) -> Any:
        """OpenAI-compatible chat completions subset backed by the existing RAD ask pipeline.

        Security guarantees:
        - Project, source, active snapshot, allowed tables, and AI config are resolved
          EXCLUSIVELY from the authenticated API key's project record.
        - Caller-supplied ``project_id``, ``source_id``, ``snapshot_id``, ``model``, or SQL
          are strictly ignored as authorities.
        - Streaming uses staged SSE (safe completion chunks once the discrete RAD pipeline
          finishes, ending with ``data: [DONE]``) with timeout & disconnect guards.
        """
        t0 = time.perf_counter()
        req_id = getattr(request.state, "request_id", new_id("req"))
        proj = principal.project
        is_stream = bool(payload.get("stream", False))
        log_repo = request.app.state.project_logs

        def _log(
            status_code: int,
            *,
            error_code: str | None = None,
            provider_used: str | None = None,
            model_used: str | None = None,
            usage: dict[str, int] | None = None,
        ) -> None:
            log_repo.record_request(
                request_id=req_id,
                project_id=principal.project_id,
                api_key_id=principal.api_key_id,
                external_user_id=principal.external_user_id if principal.external_user_id != "_shared" else None,
                endpoint="/v1/chat/completions",
                status_code=status_code,
                error_code=error_code,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                stream=is_stream,
                provider_used=provider_used,
                model_used=model_used,
                prompt_tokens=usage["prompt_tokens"] if usage else None,
                completion_tokens=usage["completion_tokens"] if usage else None,
                total_tokens=usage["total_tokens"] if usage else None,
            )

        try:
            messages = payload.get("messages")
            if not isinstance(messages, list) or not messages:
                raise ValidationError("'messages' must be a non-empty list.")
            question = ""
            for msg in reversed(messages):
                if isinstance(msg, dict) and str(msg.get("role") or "").lower() == "user":
                    content = msg.get("content")
                    question = str(content or "").strip() if not isinstance(content, list) else " ".join(
                        str(part.get("text") or "") for part in content if isinstance(part, dict)
                    ).strip()
                    break
            if not question:
                raise ValidationError("At least one user message with non-empty content is required.")
            if len(question) > 4000:
                raise ValidationError("Message content exceeds maximum length (4000 characters).")

            if not proj.get("source_id") or not proj.get("active_snapshot_id"):
                raise CatalogNotReadyError("The project catalog is not active yet.")

            # Validate source & snapshot ownership server-side
            try:
                src, store = require_store_for_source(
                    request.app.state.container, principal.workspace_id, proj["source_id"]
                )
                snap = store.snapshots.get(
                    principal.workspace_id, proj["active_snapshot_id"], include_objects=False
                )
            except Exception as exc:
                raise SourceUnavailableError("Project database source is unavailable.") from exc
            if snap is None or snap.source_id != src.id:
                raise CatalogNotReadyError("Active metadata snapshot is invalid for this project's source.")

            perms = request.app.state.project_perms.list_for_project(principal.project_id)
            roles = request.app.state.project_perms.list_role_policies(principal.project_id)
            sql_policy = build_effective_sql_policy(
                project=proj,
                permissions=perms,
                role_policies=roles,
                external_role=principal.external_role,
            )
            if not sql_policy.allowed_tables:
                raise CatalogNotReadyError("Project has no approved tables configured.")

            ai_cfg = request.app.state.project_ai.get(principal.project_id)
            ai_mgr = request.app.state.project_ai_pool.resolve(
                project=proj, ai_cfg=ai_cfg, global_manager=get_global_ai_manager(request)
            )

            # Determine scoped user/session (never trust raw 'user' field for auth)
            ext_user = principal.external_user_id
            if proj.get("trust_mode") == "shared_project" and payload.get("user"):
                ext_user = str(payload["user"]).strip()[:200] or "_shared"
            ext_session_id = str(payload.get("session_id") or "default").strip()[:128] or "default"
            sess_map = request.app.state.project_sessions.get_or_create(
                project_id=principal.project_id,
                external_user_id=ext_user,
                external_session_id=ext_session_id,
                source_id=src.id,
                snapshot_id=snap.id,
            )

            pctx = ProjectRuntimeContext(
                project_id=principal.project_id,
                workspace_id=principal.workspace_id,
                source_id=src.id,
                snapshot_id=snap.id,
                sql_policy=sql_policy,
                ai_manager=ai_mgr,
                external_user_id=ext_user,
                external_role=principal.external_role,
                internal_session_id=sess_map["internal_session_id"],
                expose_sql=bool(proj.get("expose_sql", False)),
                max_rows=sql_policy.max_rows,
                request_id=req_id,
                cache_scope=f"{principal.project_id}:{snap.id}:{proj.get('policy_version', 1)}:{principal.external_role or '_all'}",
            )

            # Run blocking ask pipeline in threadpool so asyncio stays responsive
            res = await asyncio.wait_for(
                asyncio.to_thread(
                    run_ask_pipeline,
                    request=request,
                    ws_id=principal.workspace_id,
                    source_id=src.id,
                    payload={"question": question, "snapshot_id": snap.id},
                    project_ctx=pctx,
                ),
                timeout=float(request.app.state.settings.project_stream_max_seconds),
            )
        except TimeoutError:
            err = SourceUnavailableError("Request timed out.")
            _log(err.status_code, error_code=err.code)
            return _v1_error_response(req_id, err)
        except UDBError as exc:
            _log(exc.status_code, error_code=exc.code)
            return _v1_error_response(req_id, exc)
        except Exception:
            logger.exception("runtime_chat_error", project_id=principal.project_id, request_id=req_id)
            _log(500, error_code="INTERNAL_ERROR")
            return JSONResponse(
                status_code=500,
                headers={"X-Request-Id": req_id},
                content={
                    "request_id": req_id,
                    "error": {
                        "code": "INTERNAL_ERROR",
                        "message": "An unexpected error occurred while processing the request.",
                    },
                },
            )

        # Map pipeline errors to stable HTTP codes without leaking internals
        if res.get("error"):
            err_msg = str(res["error"]).lower()
            val = res.get("validation")
            if val is not None and not val.get("valid", True):
                rej = QueryRejectedError("The generated query was rejected by safety policy.")
                _log(
                    rej.status_code,
                    error_code=rej.code,
                    provider_used=res.get("provider_used"),
                    model_used=res.get("model_used"),
                )
                return _v1_error_response(req_id, rej)
            if "ai provider" in err_msg or "ollama" in err_msg:
                ai_err = AIProviderUnavailableError("Configured AI provider is unavailable.")
                _log(ai_err.status_code, error_code=ai_err.code)
                return _v1_error_response(req_id, ai_err)
            if "read-only execution failed" in err_msg or "timeout" in err_msg:
                src_err = SourceUnavailableError("Database source failed to execute the query.")
                _log(src_err.status_code, error_code=src_err.code)
                return _v1_error_response(req_id, src_err)
            rej = QueryRejectedError("Unable to answer this question safely.")
            _log(rej.status_code, error_code=rej.code)
            return _v1_error_response(req_id, rej)

        answer_text = _format_answer_text(res)
        usage = _safe_usage(res)
        created_ts = int(time.time())
        cmpl_id = f"chatcmpl_{req_id}"
        max_bytes = int(request.app.state.settings.project_max_response_bytes)

        if not is_stream:
            body: dict[str, Any] = {
                "id": cmpl_id,
                "object": "chat.completion",
                "created": created_ts,
                "model": "rad-project",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": answer_text},
                        "finish_reason": "stop",
                    }
                ],
                "session_id": ext_session_id,
                "request_id": req_id,
            }
            if usage is not None:
                body["usage"] = usage
            encoded = json.dumps(body).encode("utf-8")
            if len(encoded) > max_bytes:
                body["choices"][0]["message"]["content"] = answer_text[: max(1000, max_bytes // 2)] + "\n…[truncated]"
            _log(
                200,
                provider_used=res.get("provider_used"),
                model_used=res.get("model_used"),
                usage=usage,
            )
            return JSONResponse(status_code=200, content=body, headers={"X-Request-Id": req_id})

        # Staged SSE streaming (emits safe assistant delta chunks after discrete pipeline completes)
        max_stream_s = float(request.app.state.settings.project_stream_max_seconds)
        _log(
            200,
            provider_used=res.get("provider_used"),
            model_used=res.get("model_used"),
            usage=usage,
        )

        async def _event_stream() -> AsyncIterator[str]:
            deadline = time.monotonic() + max_stream_s
            role_chunk = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": "rad-project",
                "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(role_chunk)}\n\n"
            chunk_size = 80
            for idx in range(0, len(answer_text), chunk_size):
                if await request.is_disconnected() or time.monotonic() > deadline:
                    return
                piece = answer_text[idx : idx + chunk_size]
                delta_chunk = {
                    "id": cmpl_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": "rad-project",
                    "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                }
                yield f"data: {json.dumps(delta_chunk)}\n\n"
                await asyncio.sleep(0)
            finish_chunk = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": "rad-project",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(finish_chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={
                "X-Request-Id": req_id,
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return admin, runtime
