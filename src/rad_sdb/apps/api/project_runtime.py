"""Project runtime context, isolated AI manager pool, policy builder, and readiness checks."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

from rad_sdb.agent.providers import AIProviderConfig, HotSwapAIManager, OllamaSettings
from rad_sdb.core.config import Settings
from rad_sdb.core.errors import UserNotAuthorizedError
from rad_sdb.core.secrets import DefaultSecretResolver
from rad_sdb.core.vault import SecretVault
from rad_sdb.intelligence.policy import ProjectSQLPolicy


@dataclass(frozen=True)
class ProjectRuntimeContext:
    """Immutable per-request context passed into the existing RAD ask pipeline."""

    project_id: str
    workspace_id: str
    source_id: str
    snapshot_id: str
    sql_policy: ProjectSQLPolicy
    ai_manager: HotSwapAIManager
    external_user_id: str
    external_role: str | None
    internal_session_id: str
    expose_sql: bool
    max_rows: int
    request_id: str
    cache_scope: str
    rolling_summary: str = ""
    skip_turn_persist: bool = False


class SnapshotObjectCache:
    """Bounded TTL cache for immutable ``CatalogSnapshot`` objects (with columns).

    Eliminates duplicate full-schema DB reloads on repeated ``/v1/chat/completions`` calls.
    """

    def __init__(self, *, ttl_seconds: float = 60.0, max_entries: int = 64) -> None:
        self._ttl = ttl_seconds
        self._max = max_entries
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str, str], tuple[float, Any]] = {}

    def get(self, workspace_id: str, source_id: str, snapshot_id: str) -> Any | None:
        key = (workspace_id, source_id, snapshot_id)
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            exp, snap = item
            if exp <= now:
                self._entries.pop(key, None)
                return None
            return snap

    def put(self, workspace_id: str, source_id: str, snapshot_id: str, snap: Any) -> None:
        key = (workspace_id, source_id, snapshot_id)
        now = time.monotonic()
        with self._lock:
            if len(self._entries) >= self._max and key not in self._entries:
                expired = [k for k, (e, _v) in self._entries.items() if e <= now]
                for k in expired:
                    self._entries.pop(k, None)
                if len(self._entries) >= self._max:
                    oldest_key = min(self._entries, key=lambda k: self._entries[k][0])
                    self._entries.pop(oldest_key, None)
            self._entries[key] = (now + self._ttl, snap)

    def invalidate_source(self, source_id: str) -> None:
        with self._lock:
            for k in [k for k in self._entries if k[1] == source_id]:
                self._entries.pop(k, None)


class ProjectAIManagerPool:
    """Maintains isolated, non-persisting ``HotSwapAIManager`` instances per project."""

    def __init__(self, settings: Settings, vault: SecretVault) -> None:
        self._settings = settings
        self._vault = vault
        self._lock = threading.Lock()
        self._pool: dict[tuple[str, int], HotSwapAIManager] = {}

    def resolve(
        self,
        *,
        project: dict[str, Any],
        ai_cfg: dict[str, Any] | None,
        global_manager: HotSwapAIManager,
    ) -> HotSwapAIManager:
        if project.get("inherit_global_ai", True) or ai_cfg is None:
            return global_manager

        proj_id = project["id"]
        ver = int(ai_cfg.get("config_version") or 1)
        cache_key = (proj_id, ver)
        with self._lock:
            existing = self._pool.get(cache_key)
            if existing is not None:
                return existing

            # Drop stale versions for this project
            for k in [k for k in self._pool if k[0] == proj_id]:
                old = self._pool.pop(k)
                old.close()

            api_key: str | None = None
            vault_key = ai_cfg.get("secret_vault_key")
            if vault_key:
                api_key = self._vault.get_secret(str(vault_key))

            cfg_obj = AIProviderConfig(
                provider=str(ai_cfg.get("provider") or "builtin"),
                model=str(ai_cfg.get("model") or "udb-deterministic-v1"),
                base_url=str(ai_cfg.get("base_url") or ""),
                secret_ref_uri=str(ai_cfg.get("secret_ref_uri") or "none://"),
                temperature=max(0.0, min(float(ai_cfg.get("temperature") or 0.0), 1.0)),
                max_rows=int(ai_cfg.get("max_rows") or project.get("max_rows") or 200),
            )
            resolver = DefaultSecretResolver(allowed_file_dir=self._settings.secret_files_dir)
            mgr = HotSwapAIManager(
                secret_resolver=resolver,
                ollama_settings=OllamaSettings.from_app_settings(self._settings),
                initial_config=cfg_obj,
                initial_api_key=api_key,
                persist_enabled=False,
            )
            self._pool[cache_key] = mgr
            return mgr

    def invalidate(self, project_id: str) -> None:
        with self._lock:
            for k in [k for k in self._pool if k[0] == project_id]:
                old = self._pool.pop(k)
                old.close()

    def close_all(self) -> None:
        with self._lock:
            items = list(self._pool.values())
            self._pool.clear()
        for mgr in items:
            mgr.close()


def build_effective_sql_policy(
    *,
    project: dict[str, Any],
    permissions: list[dict[str, Any]],
    role_policies: list[dict[str, Any]],
    external_role: str | None,
) -> ProjectSQLPolicy:
    """Build deterministic table/column policy for a project request.

    If ``external_role`` is verified and role policies exist for the project,
    the role must be explicitly defined and its table list is intersected with
    the project allowlist (fail-closed).
    """
    allowed_tables: set[str] = set()
    blocked_cols: dict[str, set[str]] = {}
    for p in permissions:
        if not p.get("is_allowed"):
            continue
        tname = str(p.get("table_name") or "").strip().lower()
        sname = str(p.get("schema_name") or "").strip().lower()
        if not tname:
            continue
        allowed_tables.add(tname)
        if sname:
            allowed_tables.add(f"{sname}.{tname}")
        bcols = {str(c).strip().lower() for c in (p.get("blocked_columns") or []) if str(c).strip()}
        if bcols:
            blocked_cols.setdefault(tname, set()).update(bcols)
            if sname:
                blocked_cols.setdefault(f"{sname}.{tname}", set()).update(bcols)

    eff_max_rows = int(project.get("max_rows") or 200)

    if role_policies and (external_role or project.get("trust_mode") == "signed_hmac"):
        if not external_role:
            raise UserNotAuthorizedError(
                "A verified end-user role is required because role policies are configured for this project."
            )
        matched = next(
            (rp for rp in role_policies if str(rp.get("external_role") or "").lower() == external_role.lower()),
            None,
        )
        if matched is None:
            raise UserNotAuthorizedError(
                f"Role '{external_role}' is not authorized for this project."
            )
        role_allowed = {str(t).strip().lower() for t in (matched.get("allowed_tables") or []) if str(t).strip()}
        allowed_tables = allowed_tables & role_allowed
        for tbl_k, cols_v in (matched.get("blocked_columns") or {}).items():
            tk = str(tbl_k).strip().lower()
            blocked_cols.setdefault(tk, set()).update(
                str(c).strip().lower() for c in cols_v if str(c).strip()
            )
        if matched.get("max_rows") is not None:
            eff_max_rows = min(eff_max_rows, int(matched["max_rows"]))

    return ProjectSQLPolicy(
        project_id=project["id"],
        allowed_tables=frozenset(allowed_tables),
        blocked_columns={k: frozenset(v) for k, v in blocked_cols.items()},
        allow_system_catalogs=bool(project.get("allow_system_catalogs", False)),
        max_rows=max(1, min(eff_max_rows, 500)),
        policy_version=str(project.get("policy_version") or 1),
    )


def check_project_readiness(
    *,
    project: dict[str, Any],
    source_exists: bool,
    snapshot_valid: bool,
    permissions: list[dict[str, Any]],
    ai_cfg: dict[str, Any] | None,
    global_ai_state: dict[str, Any],
    api_keys: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute actionable readiness status for the Projects & Integration UI."""
    allowed_count = sum(1 for p in permissions if p.get("is_allowed"))
    active_key_count = sum(1 for k in api_keys if k.get("status") == "active")

    if project.get("inherit_global_ai", True):
        ai_provider = str((global_ai_state.get("config") or {}).get("provider") or "builtin")
        ai_model = str((global_ai_state.get("config") or {}).get("model") or "udb-deterministic-v1")
        ai_ready = ai_provider in ("builtin", "ollama") or bool(global_ai_state.get("has_api_key"))
        ai_mode = "global"
    elif ai_cfg is not None:
        ai_provider = str(ai_cfg.get("provider") or "builtin")
        ai_model = str(ai_cfg.get("model") or "udb-deterministic-v1")
        ai_ready = ai_provider in ("builtin", "ollama") or bool(ai_cfg.get("has_api_key")) or str(ai_cfg.get("secret_ref_uri") or "none://") != "none://"
        ai_mode = "project"
    else:
        ai_provider = "unconfigured"
        ai_model = ""
        ai_ready = False
        ai_mode = "project"

    missing: list[str] = []
    if not source_exists:
        missing.append("Connect a valid database source.")
    if not snapshot_valid:
        missing.append("Scan and activate a metadata snapshot for this source.")
    if allowed_count == 0:
        missing.append("Allow at least one table in the metadata access policy.")
    if not ai_ready:
        missing.append("Configure a valid AI provider/model credential.")
    if active_key_count == 0:
        missing.append("Generate an active runtime API key.")

    return {
        "project_id": project["id"],
        "status": project["status"],
        "source_ready": source_exists,
        "catalog_ready": snapshot_valid,
        "permissions_ready": allowed_count > 0,
        "allowed_table_count": allowed_count,
        "ai_ready": ai_ready,
        "ai_mode": ai_mode,
        "ai_provider": ai_provider,
        "ai_model": ai_model,
        "api_key_ready": active_key_count > 0,
        "active_key_count": active_key_count,
        "overall_ready": len(missing) == 0,
        "missing_steps": missing,
    }
