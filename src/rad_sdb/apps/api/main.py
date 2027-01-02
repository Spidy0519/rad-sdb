"""FastAPI application factory wiring core, metadata, reference_model, storage, and intelligence."""

from __future__ import annotations

import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse

from rad_sdb.apps.worker.runner import ScanWorker
from rad_sdb.connectors.base import SourceConnectionSpec
from rad_sdb.connectors.registry import ConnectorRegistry
from rad_sdb.core.config import Settings, get_settings
from rad_sdb.core.db_providers import (
    mask_connection_url,
    parse_custom_db_url,
    parse_mongo_uri,
    provider_catalog_payload,
    resolve_engine_family,
    resolve_sqlglot_dialect,
    validate_database_host,
)
from rad_sdb.core.errors import ConflictError, NotFoundError, UDBError, ValidationError
from rad_sdb.core.ids import new_id
from rad_sdb.core.logging import get_logger
from rad_sdb.core.secrets import DefaultSecretResolver, SecretRef
from rad_sdb.core.vault import SecretVault
from rad_sdb.intelligence.context_builder import (
    SnapshotContextCache,
    build_context_packet,
    extract_query_tokens,
)
from rad_sdb.intelligence.join_graph import build_join_graph
from rad_sdb.intelligence.search import search_catalog
from rad_sdb.metadata.activation import execute_scan_and_activate, rollback_snapshot
from rad_sdb.metadata.diff import diff_snapshots
from rad_sdb.metadata.models import CatalogSnapshot, DataSource, Workspace
from rad_sdb.reference_model.loader import build_model_version, load_reference_model_text
from rad_sdb.reference_model.matcher import match_snapshot
from rad_sdb.reference_model.models import MappingStatus
from rad_sdb.reference_model.review import apply_review_decision, revalidate_mappings_for_snapshot
from rad_sdb.storage.connection_registry import ConnectionRegistry
from rad_sdb.storage.control_db import ControlDatabase
from rad_sdb.storage.control_repositories import (
    ProjectAIConfigRepository,
    ProjectAPIKeyRepository,
    ProjectAuditRepository,
    ProjectLogRepository,
    ProjectPermissionRepository,
    ProjectRepository,
    ProjectSessionRepository,
)
from rad_sdb.storage.database import MetadataDatabase
from rad_sdb.storage.in_db_manager import (
    InDBCatalogManager,
    SourceCatalogStore,
    format_metadata_location,
)
from rad_sdb.storage.repositories import (
    SQLDataSourceRepository,
    SQLDiffRepository,
    SQLReferenceModelRepository,
    SQLScanJobRepository,
    SQLScanRunRepository,
    SQLSnapshotRepository,
    SQLWorkspaceRepository,
)

from .auth import Principal, enforce_workspace_access, get_principal, parse_token_map
from .project_auth import (
    ProjectRateLimiter,
    ReplayNonceCache,
    resolve_api_key_pepper,
)
from .project_routes import build_project_routers
from .project_runtime import ProjectAIManagerPool, ProjectRuntimeContext, SnapshotObjectCache
from .schemas import (
    CreateSourceRequest,
    ImportReferenceModelRequest,
    PaginatedResponse,
    RunMatchRequest,
    SubmitReviewRequest,
    TestSourceConfigRequest,
    TriggerScanRequest,
)

logger = get_logger("rad_sdb.apps.api")


@dataclass
class AppContainer:
    storage_mode: str
    registry: ConnectorRegistry
    conn_registry: ConnectionRegistry | None = None
    in_db_manager: InDBCatalogManager | None = None
    db: MetadataDatabase | None = None
    workspaces: SQLWorkspaceRepository | None = None
    sources: SQLDataSourceRepository | None = None
    runs: SQLScanRunRepository | None = None
    snapshots: SQLSnapshotRepository | None = None
    diffs: SQLDiffRepository | None = None
    jobs: SQLScanJobRepository | None = None
    ref_models: SQLReferenceModelRepository | None = None
    worker: ScanWorker | None = None
    settings: Settings | None = None

    def dispose(self) -> None:
        if self.in_db_manager is not None:
            self.in_db_manager.dispose_all()
        if self.db is not None:
            self.db.dispose()


def build_container(settings: Settings, *, secret_vault: SecretVault | None = None) -> AppContainer:
    resolver = DefaultSecretResolver(
        allowed_file_dir=settings.secret_files_dir,
        vault=secret_vault,
    )
    registry = ConnectorRegistry(secret_resolver=resolver)

    if settings.storage_mode == "in_db":
        return AppContainer(
            storage_mode="in_db",
            registry=registry,
            conn_registry=ConnectionRegistry(settings.connections_registry_path),
            in_db_manager=InDBCatalogManager(
                resolver,
                pg_schema=settings.metadata_schema_pg,
                allow_sidecar_catalog=settings.allow_sidecar_catalog,
            ),
            settings=settings,
        )

    if settings.storage_mode != "separate":
        raise ValueError(
            f"Invalid UDB_STORAGE_MODE '{settings.storage_mode}'. Use 'in_db' (default)."
        )

    if not settings.allow_legacy_separate:
        raise ValueError(
            "UDB_STORAGE_MODE=separate is disabled by default because RAD-SDB stores metadata, "
            "chat history, follow-ups, and memory inside the connected database ('in_db'). "
            "Set UDB_ALLOW_LEGACY_SEPARATE=true only for legacy migration or read-only inspection."
        )

    try:
        db = MetadataDatabase(settings.metadata_db_url)
        db.create_schema()
    except Exception as exc:
        raise RuntimeError(
            f"Failed to initialize RAD-SDB local metadata storage ({mask_connection_url(settings.metadata_db_url)}). "
            "Refusing to fall back to in-database metadata tables inside source databases."
        ) from exc
    ws_repo = SQLWorkspaceRepository(db)
    ws_repo.create(Workspace(id=settings.default_workspace_id, name=settings.default_workspace_name))
    src_repo = SQLDataSourceRepository(db)
    run_repo = SQLScanRunRepository(db)
    snap_repo = SQLSnapshotRepository(db)
    diff_repo = SQLDiffRepository(db)
    job_repo = SQLScanJobRepository(db)
    rm_repo = SQLReferenceModelRepository(db)
    worker = ScanWorker(
        job_repo=job_repo,
        source_repo=src_repo,
        run_repo=run_repo,
        snapshot_repo=snap_repo,
        diff_repo=diff_repo,
        registry=registry,
        batch_size=settings.scan_batch_size,
    )
    return AppContainer(
        storage_mode="separate",
        registry=registry,
        db=db,
        workspaces=ws_repo,
        sources=src_repo,
        runs=run_repo,
        snapshots=snap_repo,
        diffs=diff_repo,
        jobs=job_repo,
        ref_models=rm_repo,
        worker=worker,
        settings=settings,
    )


def _spec_for_source(src: DataSource) -> SourceConnectionSpec:
    return SourceConnectionSpec(
        provider=src.provider.value,
        database_name=src.database_name,
        host=src.host,
        port=src.port,
        username=src.username,
        secret_ref=src.secret_ref,
        include_schemas=src.include_schemas,
        exclude_schemas=src.exclude_schemas,
        extra_options=dict(src.extra_options or {}),
    )


def _meta_location(src: DataSource, cfg: Settings) -> str:
    if cfg.storage_mode == "in_db":
        return format_metadata_location(src, pg_schema=cfg.metadata_schema_pg)
    return cfg.metadata_db_url


def _source_payload(
    src: DataSource,
    cfg: Settings,
    *,
    drift_status: str = "unknown",
) -> dict[str, Any]:
    data = src.model_dump(mode="json")
    data["meta_location"] = _meta_location(src, cfg)
    data["storage_mode"] = cfg.storage_mode
    data["drift_status"] = drift_status
    return data


def _require_store_for_source(
    c: AppContainer,
    ws_id: str,
    source_id: str,
) -> tuple[DataSource, SourceCatalogStore | AppContainer]:
    if c.storage_mode == "in_db":
        assert c.conn_registry is not None and c.in_db_manager is not None
        src = c.conn_registry.get(ws_id, source_id)
        if src is None:
            raise NotFoundError("Data source not found.", details={"source_id": source_id})
        try:
            store = c.in_db_manager.get_store(src)
        except Exception as exc:
            raise ValidationError(
                f"Cannot initialize in-database metadata tables (_udb_*) in '{src.database_name}'. "
                f"Ensure the database is reachable and the user has CREATE TABLE/INDEX permission: {exc}"
            ) from exc
        fresh = store.sources.get(ws_id, source_id) or src
        return fresh, store

    assert c.sources is not None
    src = c.sources.get(ws_id, source_id)
    if src is None:
        raise NotFoundError("Data source not found.", details={"source_id": source_id})
    return src, c


def _list_sources_raw(c: AppContainer, ws_id: str) -> list[DataSource]:
    if c.storage_mode == "in_db":
        assert c.conn_registry is not None
        return c.conn_registry.list_by_workspace(ws_id)
    assert c.sources is not None
    return c.sources.list_by_workspace(ws_id)


def _find_store_for_snapshot(
    c: AppContainer,
    ws_id: str,
    snapshot_id: str,
) -> tuple[DataSource | None, SourceCatalogStore | AppContainer] | None:
    if c.storage_mode == "in_db":
        assert c.conn_registry is not None and c.in_db_manager is not None
        for src in c.conn_registry.list_by_workspace(ws_id):
            try:
                store = c.in_db_manager.get_store(src)
            except Exception:
                continue
            if store.snapshots.get(ws_id, snapshot_id, include_objects=False) is not None:
                return src, store
        return None

    assert c.snapshots is not None
    snap = c.snapshots.get(ws_id, snapshot_id, include_objects=False)
    if snap is None:
        return None
    assert c.sources is not None
    return c.sources.get(ws_id, snap.source_id), c


def _rebuild_index_for_snapshot(
    store: SourceCatalogStore,
    ws_id: str,
    source_id: str,
    snapshot: CatalogSnapshot,
) -> int:
    approved = store.ref_models.list_candidates(
        ws_id, source_id=source_id, status=MappingStatus.APPROVED, limit=2000
    )
    return store.rebuild_search_index(snapshot, approved)


def _record_fingerprint_and_index(
    c: AppContainer,
    src: DataSource,
    store: SourceCatalogStore,
    full_snap: CatalogSnapshot,
) -> None:
    conn = c.registry.create(_spec_for_source(src))
    try:
        fp = conn.compute_live_fingerprint()
    finally:
        conn.close()
    store.save_fingerprint(
        src.workspace_id,
        full_snap.id,
        fingerprint_hash=fp.fingerprint_hash,
        object_count=fp.object_count,
        column_count=fp.column_count,
    )
    _rebuild_index_for_snapshot(store, src.workspace_id, src.id, full_snap)


def _run_scan_with_in_db_hooks(
    c: AppContainer,
    src: DataSource,
    store: SourceCatalogStore | AppContainer,
    *,
    ws_id: str,
    trigger: str,
    batch_size: int,
    allow_empty_snapshot: bool = False,
) -> tuple[Any, CatalogSnapshot | None, int]:
    assert store.sources is not None
    assert store.runs is not None
    assert store.snapshots is not None
    assert store.diffs is not None
    assert store.ref_models is not None
    # Ensure separate-mode scans can discover pre-existing _udb_* tables inside MySQL/MariaDB sources
    if (
        c.storage_mode == "separate"
        and src.provider.value in ("mysql", "mariadb")
        and not (src.extra_options or {}).get("include_udb_tables")
    ):
        new_opts = dict(src.extra_options or {})
        new_opts["include_udb_tables"] = True
        src = store.sources.update(src.model_copy(update={"extra_options": new_opts}))
    run, snap = execute_scan_and_activate(
        workspace_id=ws_id,
        source_id=src.id,
        trigger=trigger,
        source_repo=store.sources,
        run_repo=store.runs,
        snapshot_repo=store.snapshots,
        diff_repo=store.diffs,
        registry=c.registry,
        batch_size=batch_size,
        allow_empty_snapshot=allow_empty_snapshot,
    )
    stale_count = 0
    full_snap: CatalogSnapshot | None = None
    if snap is not None:
        full_snap = store.snapshots.get(ws_id, snap.id, include_objects=True)
        if full_snap is not None:
            stale = revalidate_mappings_for_snapshot(
                repo=store.ref_models,
                workspace_id=ws_id,
                source_id=src.id,
                new_snapshot=full_snap,
            )
            stale_count = len(stale)
            if isinstance(store, SourceCatalogStore):
                try:
                    _record_fingerprint_and_index(c, src, store, full_snap)
                except Exception as exc:
                    logger.warning("fingerprint_or_index_failed", source_id=src.id, error=str(exc))
    return run, full_snap or snap, stale_count


def _ensure_fresh_snapshot(
    c: AppContainer,
    src: DataSource,
    store: SourceCatalogStore | AppContainer,
    *,
    ws_id: str,
    cfg: Settings,
    auto_detect: bool,
) -> tuple[CatalogSnapshot | None, bool, bool]:
    """Check lightweight live DDL fingerprint and auto-rescan only when schema drifted."""
    assert store.snapshots is not None
    active_snap = (
        store.snapshots.get(ws_id, src.active_snapshot_id, include_objects=True)
        if src.active_snapshot_id
        else None
    )
    if not auto_detect or not isinstance(store, SourceCatalogStore):
        return active_snap, False, False

    try:
        conn = c.registry.create(_spec_for_source(src))
        try:
            live_fp = conn.compute_live_fingerprint()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("drift_check_skipped", source_id=src.id, error=str(exc))
        return active_snap, False, False

    stored_fp = store.get_fingerprint(ws_id)
    if (
        active_snap is not None
        and stored_fp is not None
        and stored_fp.fingerprint_hash == live_fp.fingerprint_hash
    ):
        return active_snap, True, False

    # First-time fingerprint or DDL drift detected -> atomic rescan & index rebuild
    _run, new_snap, _stale = _run_scan_with_in_db_hooks(
        c,
        src,
        store,
        ws_id=ws_id,
        trigger="auto_drift",
        batch_size=cfg.scan_batch_size,
        allow_empty_snapshot=False,
    )
    if new_snap is not None:
        return new_snap, True, True
    return active_snap, True, False


def _resolve_workspace(
    request: Request,
    principal: Principal = Depends(get_principal),  # noqa: B008
    x_workspace_id: str | None = Header(default=None),
) -> str:
    ws_id = x_workspace_id or request.app.state.settings.default_workspace_id
    return enforce_workspace_access(principal, ws_id)


def create_app(
    settings: Settings | None = None,
    *,
    container: AppContainer | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    cfg = settings or get_settings()
    vault_dir = Path(cfg.secret_files_dir).resolve().parent
    secret_vault = SecretVault(vault_dir, prefer_keyring=cfg.prefer_os_keyring)
    container_obj = container or build_container(cfg, secret_vault=secret_vault)
    mcp_holder: dict[str, Any] = {"server": None, "mounted": False}

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        srv = mcp_holder["server"]
        if srv is not None:
            async with srv.session_manager.run():
                yield
        else:
            yield
        if container is None:
            container_obj.dispose()
        if app.state.ai_manager is not None:
            app.state.ai_manager.close()
        app.state.project_ai_pool.close_all()
        app.state.control_db.dispose()

    app = FastAPI(
        title="RAD-SDB (Universal Database Intelligence Platform)",
        version="0.1.4",
        description="Deterministic schema discovery, immutable metadata catalog, Reference Model semantics, API, SDK, MCP, and dashboard.",
        lifespan=_lifespan,
    )
    control_db = ControlDatabase(cfg.control_db_url)
    control_db.create_schema()

    app.state.settings = cfg
    app.state.token_map = parse_token_map(cfg.api_tokens)
    app.state.container = container_obj
    app.state.ai_manager = None
    app.state.ai_memory = None
    app.state.context_cache = SnapshotContextCache()
    app.state.snapshot_cache = SnapshotObjectCache(ttl_seconds=60.0, max_entries=64)
    app.state.drift_checked_at = {}
    app.state.dashboard_wsgi = None
    app.state.control_db = control_db
    app.state.projects = ProjectRepository(control_db)
    app.state.project_perms = ProjectPermissionRepository(control_db)
    app.state.project_ai = ProjectAIConfigRepository(control_db)
    app.state.project_keys = ProjectAPIKeyRepository(control_db)
    app.state.project_sessions = ProjectSessionRepository(control_db)
    app.state.project_logs = ProjectLogRepository(control_db)
    app.state.project_audit = ProjectAuditRepository(control_db)
    # Apply configured non-destructive retention pruning on startup
    with suppress(Exception):
        app.state.project_logs.prune_older_than(cfg.project_request_retention_days)
    if cfg.chat_retention_days > 0:
        with suppress(Exception):
            app.state.project_sessions.prune_expired_sessions(retention_days=cfg.chat_retention_days)
    app.state.secret_vault = secret_vault
    app.state.api_key_pepper = resolve_api_key_pepper(cfg.api_key_pepper, secret_vault)
    app.state.project_rate_limiter = ProjectRateLimiter()
    app.state.user_nonce_cache = ReplayNonceCache()
    app.state.project_ai_pool = ProjectAIManagerPool(cfg, secret_vault)

    from fastapi.middleware.cors import CORSMiddleware
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    allowed_hosts = [h.strip() for h in cfg.allowed_hosts.split(",") if h.strip()] or [
        "127.0.0.1",
        "localhost",
        "testserver",
    ]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    cors_origins = [o.strip() for o in cfg.cors_origins.split(",") if o.strip()]
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Workspace-Id"],
        )

    from collections import defaultdict, deque

    rate_buckets: dict[str, deque[float]] = defaultdict(deque)

    @app.middleware("http")
    async def _normalize_mcp_slash_and_rate_limit(request: Request, call_next: Any) -> Any:
        # Correlation request ID for tracing and audit logs
        raw_rid = (request.headers.get("x-request-id") or "").strip()[:64]
        req_id = raw_rid if raw_rid else new_id("req")
        request.state.request_id = req_id

        # Allow Streamable HTTP clients to target either /mcp or /mcp/ without 307 redirects.
        path = request.scope.get("path") or ""
        if path == "/mcp":
            request.scope["path"] = "/mcp/"
            path = "/mcp/"
        # Reject oversized /v1/* request bodies before FastAPI parses JSON into memory.
        if path.startswith("/v1/"):
            cl_hdr = request.headers.get("content-length")
            if cl_hdr:
                try:
                    if int(cl_hdr) > 1_000_000:
                        return JSONResponse(
                            status_code=413,
                            headers={"X-Request-Id": req_id},
                            content={
                                "request_id": req_id,
                                "error": {
                                    "code": "PAYLOAD_TOO_LARGE",
                                    "message": "Request body exceeds maximum size (1 MB).",
                                },
                            },
                        )
                except ValueError:
                    pass
        # /v1/* runtime endpoints enforce dedicated per-key/per-project rate limits instead of shared proxy IP
        if path != "/healthz" and not path.startswith("/v1/") and cfg.api_rate_limit_per_minute > 0:
            client_host = (request.client.host if request.client else "unknown") or "unknown"
            now = time.monotonic()
            bucket = rate_buckets[client_host]
            cutoff = now - 60.0
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= cfg.api_rate_limit_per_minute:
                return JSONResponse(
                    status_code=429,
                    headers={"X-Request-Id": req_id, "Retry-After": "60"},
                    content={
                        "request_id": req_id,
                        "error": {
                            "code": "rate_limited",
                            "message": f"Rate limit exceeded ({cfg.api_rate_limit_per_minute} req/min).",
                        },
                    },
                )
            bucket.append(now)
        response = await call_next(request)
        response.headers.setdefault("X-Request-Id", req_id)
        return response

    def _ai_manager(request: Request) -> Any:
        if request.app.state.ai_manager is None:
            from rad_sdb.agent.providers import HotSwapAIManager, OllamaSettings

            s: Settings = request.app.state.settings
            resolver = DefaultSecretResolver(allowed_file_dir=s.secret_files_dir)
            request.app.state.ai_manager = HotSwapAIManager(
                secret_resolver=resolver,
                env_path=s.ai_env_path,
                config_path=s.ai_config_path,
                ollama_settings=OllamaSettings.from_app_settings(s),
            )
        return request.app.state.ai_manager

    def _ai_memory(request: Request) -> Any:
        if request.app.state.ai_memory is None:
            from rad_sdb.agent.memory import ConnectionMemoryStore

            request.app.state.ai_memory = ConnectionMemoryStore()
        return request.app.state.ai_memory

    @app.exception_handler(UDBError)
    async def _handle_udb_error(request: Request, exc: UDBError) -> JSONResponse:
        req_id = getattr(request.state, "request_id", None)
        headers: dict[str, str] = {}
        if req_id:
            headers["X-Request-Id"] = str(req_id)
        if exc.status_code == 429 and exc.details.get("retry_after"):
            headers["Retry-After"] = str(exc.details["retry_after"])
        body = exc.to_dict()
        if req_id and (request.url.path or "").startswith("/v1/"):
            body["request_id"] = str(req_id)
        return JSONResponse(status_code=exc.status_code, content=body, headers=headers)

    def _c(request: Request) -> AppContainer:
        return request.app.state.container

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/v1/queries/{query_id}/cancel")
    def cancel_query(
        query_id: str,
        _ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        from rad_sdb.agent.cancel import GLOBAL_QUERY_REGISTRY

        cancelled = GLOBAL_QUERY_REGISTRY.cancel(query_id)
        return {"query_id": query_id, "cancelled": cancelled}

    @app.get("/api/v1/settings")
    def runtime_settings(
        request: Request,
        _ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        s: Settings = request.app.state.settings
        return {
            "storage_mode": s.storage_mode,
            "connections_registry_path": s.connections_registry_path,
            "metadata_table_prefix": s.metadata_table_prefix,
            "metadata_schema_pg": s.metadata_schema_pg,
            "auto_detect_schema_drift": s.auto_detect_schema_drift,
            "ai_max_context_tables": s.ai_max_context_tables,
            "ai_max_context_chars": s.ai_max_context_chars,
            "default_workspace_id": s.default_workspace_id,
        }

    @app.get("/api/v1/workspaces")
    def list_workspaces(
        request: Request,
        principal: Principal = Depends(get_principal),  # noqa: B008
    ) -> list[dict[str, Any]]:
        c = _c(request)
        if c.storage_mode == "in_db":
            assert c.conn_registry is not None
            seen: dict[str, Workspace] = {
                cfg.default_workspace_id: Workspace(
                    id=cfg.default_workspace_id, name=cfg.default_workspace_name
                )
            }
            for s in c.conn_registry.list_all():
                seen.setdefault(s.workspace_id, Workspace(id=s.workspace_id, name=s.workspace_id))
            all_ws = list(seen.values())
        else:
            assert c.workspaces is not None
            all_ws = c.workspaces.list_all()
        if "*" in principal.workspace_ids:
            return [w.model_dump(mode="json") for w in all_ws]
        return [w.model_dump(mode="json") for w in all_ws if w.id in principal.workspace_ids]

    @app.get("/api/v1/providers")
    def list_providers(request: Request) -> dict[str, list[str]]:
        return {"providers": list(_c(request).registry.supported_providers())}

    @app.get("/api/v1/providers/catalog")
    def list_providers_catalog() -> dict[str, Any]:
        """Full provider catalog for the 6 allowed providers with live driver status."""
        return {"providers": provider_catalog_payload()}

    def _resolve_source_inputs(
        *,
        provider: str,
        database_name: str,
        host: str | None,
        port: int | None,
        username: str | None,
        password: str | None,
        connection_url: str | None,
        secret_ref_uri: str,
        extra_options: dict[str, Any],
    ) -> dict[str, Any]:
        opts = dict(extra_options or {})
        eff_db = (database_name or "").strip()
        eff_host = (host or "").strip() or None
        eff_port = port
        eff_user = (username or "").strip() or None
        eff_pw = password if (password is not None and password != "") else None
        masked_url = ""
        if connection_url and connection_url.strip():
            pl = provider.lower()
            if pl == "mongodb":
                parsed = parse_mongo_uri(connection_url)
                masked_url = str(parsed["masked_url"])
                eff_db = str(parsed["database_name"] or eff_db)
                eff_host = parsed["host"]
                eff_port = parsed["port"]
                eff_user = parsed["username"] or eff_user
                if parsed["password"] is not None:
                    eff_pw = str(parsed["password"])
                if parsed.get("auth_source") and not opts.get("auth_source"):
                    opts["auth_source"] = str(parsed["auth_source"])
                opts["mongo_uri"] = masked_url
                opts["masked_url"] = masked_url
            elif pl == "custom":
                parsed = parse_custom_db_url(connection_url)
                masked_url = str(parsed["masked_url"])
                eff_db = str(parsed["database_name"] or eff_db)
                eff_host = parsed["host"]
                eff_port = parsed["port"]
                eff_user = parsed["username"] or eff_user
                if parsed["password"] is not None:
                    eff_pw = str(parsed["password"])
                opts["dialect"] = parsed["dialect"]
                opts["base_engine"] = parsed["engine_family"]
                opts["masked_url"] = masked_url
                if parsed.get("query"):
                    opts["query_params"] = dict(parsed["query"])
                    if "sslmode" in parsed["query"] and "ssl_mode" not in opts:
                        opts["ssl_mode"] = str(parsed["query"]["sslmode"])
            else:
                raise ValidationError(
                    "Connection URL input is supported only for MongoDB and Custom DB. Use the provider's structured fields."
                )
        elif eff_host:
            eff_host = validate_database_host(eff_host)
        if not eff_db:
            raise ValidationError("database_name is required.")
        return {
            "provider": provider,
            "database_name": eff_db,
            "host": eff_host,
            "port": eff_port,
            "username": eff_user,
            "password": eff_pw,
            "secret_ref_uri": secret_ref_uri or "none://",
            "extra_options": opts,
            "masked_url": masked_url,
        }

    @app.post("/api/v1/sources/test-config")
    def test_source_config(
        payload: TestSourceConfigRequest,
        request: Request,
        _ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        """Validate & test an unsaved connection config (URL or manual) and list discovered schemas.

        Never persists plaintext passwords and always masks credentials in errors/responses.
        """
        s: Settings = request.app.state.settings
        try:
            resolved = _resolve_source_inputs(
                provider=payload.provider.value,
                database_name=payload.database_name,
                host=payload.host,
                port=payload.port,
                username=payload.username,
                password=payload.password,
                connection_url=payload.connection_url,
                secret_ref_uri=payload.secret_ref_uri,
                extra_options=payload.extra_options,
            )
        except ValueError as exc:
            return {
                "ok": False,
                "provider": payload.provider.value,
                "message": mask_connection_url(str(exc)),
                "schemas": [],
                "read_only_verified": False,
            }

        mem_pw = resolved["password"]
        base_resolver = DefaultSecretResolver(
            allowed_file_dir=s.secret_files_dir,
            vault=request.app.state.secret_vault,
        )

        class _TempResolver:
            def resolve(self, ref: SecretRef) -> str | None:
                if mem_pw is not None:
                    return mem_pw
                return base_resolver.resolve(ref)

        spec = SourceConnectionSpec(
            provider=payload.provider.value,
            database_name=resolved["database_name"],
            host=resolved["host"],
            port=resolved["port"],
            username=resolved["username"],
            secret_ref=SecretRef(uri=resolved["secret_ref_uri"]) if mem_pw is None else SecretRef(uri="none://"),
            extra_options=resolved["extra_options"],
        )
        tmp_registry = ConnectorRegistry(secret_resolver=_TempResolver())
        conn = tmp_registry.create(spec)
        try:
            res = conn.test_connection()
            schemas: list[str] = []
            if res.ok:
                try:
                    schemas = conn.list_schemas()
                except Exception:
                    schemas = []
            return {
                "ok": res.ok,
                "provider": res.provider,
                "engine_family": resolve_engine_family(payload.provider.value, resolved["extra_options"]),
                "server_version": res.server_version,
                "read_only_verified": res.read_only_verified,
                "schemas": schemas,
                "masked_url": resolved["masked_url"],
                "message": mask_connection_url(res.message),
            }
        except UDBError as exc:
            return {
                "ok": False,
                "provider": payload.provider.value,
                "message": mask_connection_url(exc.message),
                "schemas": [],
                "read_only_verified": False,
            }
        except Exception as exc:
            return {
                "ok": False,
                "provider": payload.provider.value,
                "message": mask_connection_url(str(exc)),
                "schemas": [],
                "read_only_verified": False,
            }
        finally:
            conn.close()

    # ── Data Sources ─────────────────────────────────────────────────────
    @app.post("/api/v1/sources", status_code=201)
    def create_source(
        payload: CreateSourceRequest,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        c = _c(request)
        s: Settings = request.app.state.settings
        try:
            resolved = _resolve_source_inputs(
                provider=payload.provider.value,
                database_name=payload.database_name,
                host=payload.host,
                port=payload.port,
                username=payload.username,
                password=payload.password,
                connection_url=payload.connection_url,
                secret_ref_uri=payload.secret_ref_uri,
                extra_options=payload.extra_options,
            )
        except ValueError as exc:
            raise ValidationError(mask_connection_url(str(exc))) from exc

        src_id = new_id("src")
        eff_secret_uri = resolved["secret_ref_uri"]
        if resolved["password"] is not None:
            vkey = f"db_src:{src_id}"
            request.app.state.secret_vault.set_secret(vkey, resolved["password"])
            eff_secret_uri = f"vault://{vkey}"

        source = DataSource(
            id=src_id,
            workspace_id=ws_id,
            name=payload.name,
            provider=payload.provider,
            host=resolved["host"],
            port=resolved["port"],
            database_name=resolved["database_name"],
            username=resolved["username"],
            secret_ref=SecretRef(uri=eff_secret_uri),
            include_schemas=tuple(payload.include_schemas),
            exclude_schemas=tuple(payload.exclude_schemas),
            extra_options=resolved["extra_options"],
            schedule_interval_minutes=payload.schedule_interval_minutes,
        )
        if c.storage_mode == "in_db":
            assert c.conn_registry is not None and c.in_db_manager is not None
            try:
                # Bootstrap _udb_* schema (or re-attach to existing row if already present)
                store = c.in_db_manager.get_store(source)
                canonical = store.sources.get(ws_id, store.source_id) or source
            except ModuleNotFoundError as exc:
                extra = source.provider.value
                raise ValidationError(
                    f"Database driver '{exc.name}' is not installed for '{extra}'. "
                    f'Install it with: pip install "rad-sdb[{extra}]" (or uv tool install --force "rad-sdb[{extra}]").'
                ) from exc
            except Exception as exc:
                raise ValidationError(
                    f"Cannot initialize in-database metadata tables (_udb_*) in '{source.database_name}'. "
                    f"Check connection settings and ensure CREATE TABLE/INDEX permission: {exc}"
                ) from exc
            created = c.conn_registry.create(canonical)
            drift = "synced" if canonical.active_snapshot_id else "pending"
            return _source_payload(created, s, drift_status=drift)

        assert c.workspaces is not None and c.sources is not None
        if c.workspaces.get(ws_id) is None:
            c.workspaces.create(Workspace(id=ws_id, name=ws_id))
        return _source_payload(c.sources.create(source), s, drift_status="separate")

    @app.get("/api/v1/sources")
    def list_sources(
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> list[dict[str, Any]]:
        c = _c(request)
        s: Settings = request.app.state.settings
        out: list[dict[str, Any]] = []
        for src in _list_sources_raw(c, ws_id):
            if c.storage_mode == "in_db":
                assert c.in_db_manager is not None
                drift = "pending"
                hydrated = src
                try:
                    store = c.in_db_manager.get_store(src)
                    hydrated = store.sources.get(ws_id, src.id) or src
                    fp = store.get_fingerprint(ws_id)
                    if fp is not None or hydrated.active_snapshot_id:
                        drift = "synced"
                except Exception:
                    drift = "unreachable"
                out.append(_source_payload(hydrated, s, drift_status=drift))
            else:
                out.append(_source_payload(src, s, drift_status="separate"))
        return out

    @app.get("/api/v1/sources/{source_id}")
    def get_source(
        source_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        c = _c(request)
        s: Settings = request.app.state.settings
        if c.storage_mode == "in_db":
            assert c.conn_registry is not None and c.in_db_manager is not None
            raw = c.conn_registry.get(ws_id, source_id)
            if raw is None:
                raise NotFoundError("Data source not found.", details={"source_id": source_id})
            drift = "pending"
            try:
                store = c.in_db_manager.get_store(raw)
                raw = store.sources.get(ws_id, source_id) or raw
                fp = store.get_fingerprint(ws_id)
                if fp is not None:
                    drift = "synced"
            except Exception:
                drift = "unreachable"
            return _source_payload(raw, s, drift_status=drift)

        assert c.sources is not None
        src = c.sources.get(ws_id, source_id)
        if src is None:
            raise NotFoundError("Data source not found.", details={"source_id": source_id})
        return _source_payload(src, s, drift_status="separate")

    @app.delete("/api/v1/sources/{source_id}")
    def delete_source(
        source_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        refs = request.app.state.projects.count_referencing_source(ws_id, source_id)
        if refs:
            names = ", ".join(p["name"] for p in refs[:5])
            raise ConflictError(
                f"Cannot delete source '{source_id}' because it is referenced by active/existing project(s): {names}.",
                details={"project_ids": [p["id"] for p in refs]},
            )
        c = _c(request)
        if c.storage_mode == "in_db":
            assert c.conn_registry is not None and c.in_db_manager is not None
            c.in_db_manager.dispose_source(source_id)
            deleted = c.conn_registry.delete(ws_id, source_id)
        else:
            assert c.sources is not None
            deleted = c.sources.delete(ws_id, source_id)
        if not deleted:
            raise NotFoundError("Data source not found.", details={"source_id": source_id})
        with suppress(Exception):
            request.app.state.secret_vault.delete_secret(f"db_src:{source_id}")
        _ai_memory(request).clear_source(ws_id, source_id)
        request.app.state.context_cache.invalidate_source(source_id)
        request.app.state.drift_checked_at.pop(source_id, None)
        return {"deleted": True, "source_id": source_id}

    @app.get("/api/v1/overview")
    def workspace_overview(
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        c = _c(request)
        s: Settings = request.app.state.settings
        sources = _list_sources_raw(c, ws_id)
        total_snapshots = 0
        total_objects = 0
        total_columns = 0
        table_sizes: list[dict[str, Any]] = []
        recent_runs: list[dict[str, Any]] = []
        succeeded_runs = 0
        total_runs = 0
        status_counts = {"approved": 0, "needs_review": 0, "rejected": 0, "stale": 0, "candidate": 0}
        total_mappings = 0
        seen_models: set[str] = set()
        meta_locations: list[dict[str, str]] = []

        for src in sources:
            meta_locations.append({"source": src.name, "location": _meta_location(src, s)})
            try:
                _fresh, store = _require_store_for_source(c, ws_id, src.id)
            except Exception:
                continue
            assert store.snapshots is not None and store.runs is not None and store.ref_models is not None
            snaps = store.snapshots.list_by_source(ws_id, src.id, limit=50)
            total_snapshots += len(snaps)
            runs = store.runs.list_by_source(ws_id, src.id, limit=25)
            total_runs += len(runs)
            succeeded_runs += sum(1 for r in runs if r.status.value == "succeeded")
            for r in runs:
                item = r.model_dump(mode="json")
                item["source_name"] = src.name
                recent_runs.append(item)
            if _fresh.active_snapshot_id:
                full = store.snapshots.get(ws_id, _fresh.active_snapshot_id, include_objects=True)
                if full is not None:
                    total_objects += full.object_count
                    total_columns += full.column_count
                    for obj in full.objects:
                        table_sizes.append(
                            {
                                "source": src.name,
                                "name": obj.name,
                                "object_type": obj.object_type.value,
                                "column_count": len(obj.columns),
                            }
                        )
            if c.storage_mode == "in_db":
                for m in store.ref_models.list_candidates(ws_id, source_id=src.id, limit=1000):
                    status_counts[m.status.value] = status_counts.get(m.status.value, 0) + 1
                    total_mappings += 1
                for mv in store.ref_models.list_versions(ws_id):
                    seen_models.add(mv.id)

        if c.storage_mode != "in_db":
            assert c.ref_models is not None
            for m in c.ref_models.list_candidates(ws_id, limit=1000):
                status_counts[m.status.value] = status_counts.get(m.status.value, 0) + 1
                total_mappings += 1
            for mv in c.ref_models.list_versions(ws_id):
                seen_models.add(mv.id)

        recent_runs.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        table_sizes.sort(key=lambda t: t["column_count"], reverse=True)
        return {
            "storage_mode": s.storage_mode,
            "meta_locations": meta_locations,
            "sources_count": len(sources),
            "snapshots_count": total_snapshots,
            "objects_count": total_objects,
            "columns_count": total_columns,
            "models_count": len(seen_models),
            "scan_total": total_runs,
            "scan_succeeded": succeeded_runs,
            "scan_success_rate": round((succeeded_runs / total_runs) * 100, 1) if total_runs else 0.0,
            "mapping_counts": status_counts,
            "mapping_total": total_mappings,
            "table_sizes": table_sizes[:10],
            "recent_runs": recent_runs[:30],
        }

    @app.post("/api/v1/sources/{source_id}/test")
    def test_source(
        source_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        c = _c(request)
        src, store = _require_store_for_source(c, ws_id, source_id)
        assert store.sources is not None
        conn = c.registry.create(_spec_for_source(src))
        try:
            res = conn.test_connection()
            if res.ok and src.read_only_verified != res.read_only_verified:
                store.sources.update(src.model_copy(update={"read_only_verified": res.read_only_verified}))
            return {
                "ok": res.ok,
                "provider": res.provider,
                "server_version": res.server_version,
                "read_only_verified": res.read_only_verified,
                "message": res.message,
                "meta_location": _meta_location(src, request.app.state.settings),
            }
        finally:
            conn.close()

    # ── Scans & Snapshots ────────────────────────────────────────────────
    @app.post("/api/v1/sources/{source_id}/scans", status_code=201)
    def trigger_scan(
        source_id: str,
        payload: TriggerScanRequest,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        c = _c(request)
        s: Settings = request.app.state.settings
        src, store = _require_store_for_source(c, ws_id, source_id)
        if payload.enqueue_only:
            assert store.jobs is not None and store.sources is not None and store.runs is not None
            assert store.snapshots is not None and store.diffs is not None
            worker = (
                ScanWorker(
                    job_repo=store.jobs,
                    source_repo=store.sources,
                    run_repo=store.runs,
                    snapshot_repo=store.snapshots,
                    diff_repo=store.diffs,
                    registry=c.registry,
                    batch_size=s.scan_batch_size,
                )
                if isinstance(store, SourceCatalogStore)
                else c.worker
            )
            assert worker is not None
            job = worker.enqueue_scan(ws_id, source_id, trigger=payload.trigger)
            return {"job": job.model_dump(mode="json")}

        run, snap, stale_count = _run_scan_with_in_db_hooks(
            c,
            src,
            store,
            ws_id=ws_id,
            trigger=payload.trigger,
            batch_size=s.scan_batch_size,
            allow_empty_snapshot=payload.allow_empty_snapshot,
        )
        return {
            "scan_run": run.model_dump(mode="json"),
            "snapshot": snap.model_dump(mode="json", exclude={"objects"}) if snap else None,
            "stale_mappings_flagged": stale_count,
            "meta_location": _meta_location(src, s),
        }

    @app.post("/api/v1/sources/{source_id}/sync")
    def sync_source_metadata(
        source_id: str,
        request: Request,
        force: bool = Query(default=False),
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        """Auto-detect live schema changes, scan read-only, diff/merge mappings, and sync locally.

        Never creates, modifies, or deletes anything inside the connected source database.
        """
        c = _c(request)
        s: Settings = request.app.state.settings
        src, store = _require_store_for_source(c, ws_id, source_id)
        assert store.sources is not None and store.snapshots is not None

        prev_snap = (
            store.snapshots.get(ws_id, src.active_snapshot_id, include_objects=True)
            if src.active_snapshot_id
            else None
        )

        # Lightweight read-only live schema fingerprint check (catalog metadata only)
        live_fp_hash: str | None = None
        live_obj_count = 0
        live_col_count = 0
        conn = c.registry.create(_spec_for_source(src))
        try:
            live_fp = conn.compute_live_fingerprint()
            live_fp_hash = live_fp.fingerprint_hash
            live_obj_count = live_fp.object_count
            live_col_count = live_fp.column_count
        except Exception as exc:
            logger.warning("sync_fingerprint_failed", source_id=source_id, error=str(exc))
            if prev_snap is not None and not force:
                return {
                    "ok": False,
                    "status": "failed",
                    "changed": False,
                    "source_id": source_id,
                    "snapshot_id": prev_snap.id,
                    "message": f"Metadata sync check failed: {mask_connection_url(str(exc))}",
                }
        finally:
            conn.close()

        stored_hash = (src.extra_options or {}).get("last_live_fingerprint")
        if isinstance(store, SourceCatalogStore):
            stored_fp = store.get_fingerprint(ws_id)
            if stored_fp is not None:
                stored_hash = stored_fp.fingerprint_hash

        if (
            not force
            and prev_snap is not None
            and live_fp_hash is not None
            and stored_hash == live_fp_hash
        ):
            return {
                "ok": True,
                "status": "up_to_date",
                "changed": False,
                "source_id": source_id,
                "snapshot_id": prev_snap.id,
                "previous_snapshot_id": prev_snap.id,
                "version_number": prev_snap.version_number,
                "added_tables": 0,
                "removed_tables": 0,
                "changed_tables": 0,
                "total_tables": prev_snap.object_count,
                "total_columns": prev_snap.column_count,
                "stale_mappings_flagged": 0,
                "meta_location": _meta_location(src, s),
                "message": (
                    f"Metadata is up to date (v{prev_snap.version_number}: "
                    f"{prev_snap.object_count} tables / {prev_snap.column_count} cols — no changes detected)."
                ),
            }

        run, new_snap, stale_count = _run_scan_with_in_db_hooks(
            c,
            src,
            store,
            ws_id=ws_id,
            trigger="sync",
            batch_size=s.scan_batch_size,
            allow_empty_snapshot=False,
        )
        if new_snap is None:
            return {
                "ok": False,
                "status": "failed",
                "changed": False,
                "source_id": source_id,
                "snapshot_id": prev_snap.id if prev_snap else None,
                "message": f"Metadata sync failed: {mask_connection_url(run.error_message or 'Scan did not produce a snapshot.')}",
            }

        # Merge / diff summary against previous active snapshot
        added = removed = changed = 0
        if prev_snap is not None:
            full_new = store.snapshots.get(ws_id, new_snap.id, include_objects=True) or new_snap
            snap_diff = diff_snapshots(prev_snap, full_new)
            for oc in snap_diff.object_changes:
                if oc.change_type.value == "added":
                    added += 1
                elif oc.change_type.value == "removed":
                    removed += 1
                else:
                    changed += 1
        else:
            added = new_snap.object_count

        # Persist fingerprint strictly in RAD-SDB's local source record (never in source DB)
        if live_fp_hash:
            fresh_src = store.sources.get(ws_id, source_id) or src
            new_opts = dict(fresh_src.extra_options or {})
            new_opts["last_live_fingerprint"] = live_fp_hash
            new_opts["last_synced_at"] = new_snap.created_at.isoformat()
            store.sources.update(fresh_src.model_copy(update={"extra_options": new_opts}))

        request.app.state.context_cache.invalidate_source(source_id)
        request.app.state.drift_checked_at.pop(source_id, None)

        summary = (
            f"Synced new metadata v{new_snap.version_number}: "
            f"+{added} added, ~{changed} changed, -{removed} removed "
            f"({new_snap.object_count} tables / {new_snap.column_count} cols)."
        )
        if stale_count:
            summary += f" Revalidated mappings ({stale_count} flagged stale for review)."

        return {
            "ok": True,
            "status": "synced",
            "changed": True,
            "source_id": source_id,
            "snapshot_id": new_snap.id,
            "previous_snapshot_id": prev_snap.id if prev_snap else None,
            "version_number": new_snap.version_number,
            "added_tables": added,
            "removed_tables": removed,
            "changed_tables": changed,
            "total_tables": new_snap.object_count or live_obj_count,
            "total_columns": new_snap.column_count or live_col_count,
            "stale_mappings_flagged": stale_count,
            "meta_location": _meta_location(src, s),
            "message": summary,
        }

    @app.get("/api/v1/sources/{source_id}/scans")
    def list_scans(
        source_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        ws_id: str = Depends(_resolve_workspace),
    ) -> list[dict[str, Any]]:
        _src, store = _require_store_for_source(_c(request), ws_id, source_id)
        assert store.runs is not None
        return [r.model_dump(mode="json") for r in store.runs.list_by_source(ws_id, source_id, limit=limit)]

    @app.get("/api/v1/scans/{run_id}")
    def get_scan(
        run_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        c = _c(request)
        if c.storage_mode == "in_db":
            for src in _list_sources_raw(c, ws_id):
                try:
                    _fresh, store = _require_store_for_source(c, ws_id, src.id)
                except Exception:
                    continue
                assert store.runs is not None
                run = store.runs.get(ws_id, run_id)
                if run is not None:
                    return run.model_dump(mode="json")
            raise NotFoundError("Scan run not found.", details={"run_id": run_id})
        assert c.runs is not None
        run = c.runs.get(ws_id, run_id)
        if run is None:
            raise NotFoundError("Scan run not found.", details={"run_id": run_id})
        return run.model_dump(mode="json")

    @app.get("/api/v1/sources/{source_id}/snapshots")
    def list_snapshots(
        source_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        ws_id: str = Depends(_resolve_workspace),
    ) -> list[dict[str, Any]]:
        _src, store = _require_store_for_source(_c(request), ws_id, source_id)
        assert store.snapshots is not None
        return [
            s.model_dump(mode="json", exclude={"objects"})
            for s in store.snapshots.list_by_source(ws_id, source_id, limit=limit)
        ]

    @app.post("/api/v1/sources/{source_id}/snapshots/{snapshot_id}/activate")
    def activate_or_rollback(
        source_id: str,
        snapshot_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        c = _c(request)
        src, store = _require_store_for_source(c, ws_id, source_id)
        assert store.snapshots is not None
        snap = rollback_snapshot(
            workspace_id=ws_id,
            source_id=source_id,
            target_snapshot_id=snapshot_id,
            snapshot_repo=store.snapshots,
        )
        if isinstance(store, SourceCatalogStore):
            full = store.snapshots.get(ws_id, snap.id, include_objects=True)
            if full is not None:
                _rebuild_index_for_snapshot(store, ws_id, src.id, full)
        return snap.model_dump(mode="json", exclude={"objects"})

    # ── Catalog Explorer, Diff, Graph, Search & Context ──────────────────
    @app.get("/api/v1/snapshots/{snapshot_id}/objects")
    def list_snapshot_objects(
        snapshot_id: str,
        request: Request,
        schema_name: str | None = None,
        search: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        found = _find_store_for_snapshot(_c(request), ws_id, snapshot_id)
        if found is None:
            raise NotFoundError("Snapshot not found.", details={"snapshot_id": snapshot_id})
        _src, store = found
        assert store.snapshots is not None
        objs, total = store.snapshots.list_objects(
            ws_id, snapshot_id, schema_name=schema_name, search=search, limit=limit, offset=offset
        )
        next_offset = offset + limit if (offset + limit) < total else None
        return PaginatedResponse(
            items=[o.model_dump(mode="json") for o in objs],
            total=total,
            limit=limit,
            offset=offset,
            next_offset=next_offset,
        ).model_dump()

    @app.get("/api/v1/snapshots/{snapshot_id}/objects/{object_id}")
    def get_snapshot_object(
        snapshot_id: str,
        object_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        found = _find_store_for_snapshot(_c(request), ws_id, snapshot_id)
        if found is None:
            raise NotFoundError("Snapshot not found.", details={"snapshot_id": snapshot_id})
        _src, store = found
        assert store.snapshots is not None
        obj = store.snapshots.get_object(ws_id, snapshot_id, object_id)
        if obj is None:
            raise NotFoundError("Schema object not found.", details={"object_id": object_id})
        return obj.model_dump(mode="json")

    @app.get("/api/v1/snapshots/{base_id}/diff/{target_id}")
    def get_snapshot_diff(
        base_id: str,
        target_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        found = _find_store_for_snapshot(_c(request), ws_id, base_id)
        if found is None:
            raise NotFoundError("One or both snapshots were not found.")
        _src, store = found
        assert store.diffs is not None and store.snapshots is not None
        cached = store.diffs.get_between(ws_id, base_id, target_id)
        if cached is not None:
            return cached.model_dump(mode="json")
        base = store.snapshots.get(ws_id, base_id, include_objects=True)
        target = store.snapshots.get(ws_id, target_id, include_objects=True)
        if base is None or target is None:
            raise NotFoundError("One or both snapshots were not found.")
        if base.source_id != target.source_id:
            raise ValidationError("Cannot diff snapshots from different data sources.")
        computed = store.diffs.save(diff_snapshots(base, target))
        return computed.model_dump(mode="json")

    @app.get("/api/v1/snapshots/{snapshot_id}/graph")
    def get_join_graph(
        snapshot_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        found = _find_store_for_snapshot(_c(request), ws_id, snapshot_id)
        if found is None:
            raise NotFoundError("Snapshot not found.", details={"snapshot_id": snapshot_id})
        _src, store = found
        assert store.snapshots is not None
        snap = store.snapshots.get(ws_id, snapshot_id, include_objects=True)
        if snap is None:
            raise NotFoundError("Snapshot not found.", details={"snapshot_id": snapshot_id})
        return build_join_graph(snap).model_dump(mode="json")

    @app.get("/api/v1/snapshots/{snapshot_id}/search")
    def search_snapshot(
        snapshot_id: str,
        request: Request,
        q: str = Query(min_length=1),
        limit: int = Query(default=25, ge=1, le=100),
        ws_id: str = Depends(_resolve_workspace),
    ) -> list[dict[str, Any]]:
        found = _find_store_for_snapshot(_c(request), ws_id, snapshot_id)
        if found is None:
            raise NotFoundError("Snapshot not found.", details={"snapshot_id": snapshot_id})
        _src, store = found
        assert store.snapshots is not None and store.ref_models is not None
        snap = store.snapshots.get(ws_id, snapshot_id, include_objects=True)
        if snap is None:
            raise NotFoundError("Snapshot not found.", details={"snapshot_id": snapshot_id})
        mappings = store.ref_models.list_candidates(ws_id, snapshot_id=snapshot_id, limit=500)
        return [h.model_dump(mode="json") for h in search_catalog(snap, q, mappings=mappings, limit=limit)]

    @app.get("/api/v1/snapshots/{snapshot_id}/context")
    def get_context(
        snapshot_id: str,
        request: Request,
        model_version_id: str | None = None,
        max_tables: int = Query(default=20, ge=1, le=100),
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        s: Settings = request.app.state.settings
        found = _find_store_for_snapshot(_c(request), ws_id, snapshot_id)
        if found is None:
            raise NotFoundError("Snapshot not found.", details={"snapshot_id": snapshot_id})
        _src, store = found
        assert store.snapshots is not None and store.ref_models is not None
        snap = store.snapshots.get(ws_id, snapshot_id, include_objects=True)
        if snap is None:
            raise NotFoundError("Snapshot not found.", details={"snapshot_id": snapshot_id})
        mappings = store.ref_models.list_candidates(
            ws_id,
            snapshot_id=snapshot_id,
            model_version_id=model_version_id,
            limit=500,
        )
        return build_context_packet(
            snap,
            mappings,
            reference_model_version_id=model_version_id,
            max_tables=max_tables,
            max_chars=s.ai_max_context_chars,
        ).model_dump(mode="json")

    # ── Reference Models & Review Queue ──────────────────────────────────
    @app.post("/api/v1/reference-models", status_code=201)
    def import_reference_model(
        payload: ImportReferenceModelRequest,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        c = _c(request)
        doc = load_reference_model_text(payload.content, fmt=payload.format)
        version = build_model_version(ws_id, doc)
        if c.storage_mode == "in_db":
            if payload.source_id:
                _src, store = _require_store_for_source(c, ws_id, payload.source_id)
                assert store.ref_models is not None
                return store.ref_models.save_version(version).model_dump(mode="json")
            sources = _list_sources_raw(c, ws_id)
            if not sources:
                raise ValidationError(
                    "Connect at least one database source before importing a Reference Model in in_db mode."
                )
            saved_ver = None
            for src in sources:
                try:
                    _fresh, store = _require_store_for_source(c, ws_id, src.id)
                except Exception:
                    continue
                assert store.ref_models is not None
                saved_ver = store.ref_models.save_version(version)
            if saved_ver is None:
                raise ValidationError("No reachable connected databases available to store the Reference Model.")
            return saved_ver.model_dump(mode="json")

        assert c.workspaces is not None and c.ref_models is not None
        if c.workspaces.get(ws_id) is None:
            c.workspaces.create(Workspace(id=ws_id, name=ws_id))
        return c.ref_models.save_version(version).model_dump(mode="json")

    @app.get("/api/v1/reference-models")
    def list_reference_models(
        request: Request,
        source_id: str | None = None,
        ws_id: str = Depends(_resolve_workspace),
    ) -> list[dict[str, Any]]:
        c = _c(request)
        if c.storage_mode == "in_db":
            if source_id:
                _src, store = _require_store_for_source(c, ws_id, source_id)
                assert store.ref_models is not None
                return [m.model_dump(mode="json") for m in store.ref_models.list_versions(ws_id)]
            seen: dict[str, Any] = {}
            for src in _list_sources_raw(c, ws_id):
                try:
                    _fresh, store = _require_store_for_source(c, ws_id, src.id)
                except Exception:
                    continue
                assert store.ref_models is not None
                for mv in store.ref_models.list_versions(ws_id):
                    seen.setdefault(mv.id, mv.model_dump(mode="json"))
            return list(seen.values())
        assert c.ref_models is not None
        return [m.model_dump(mode="json") for m in c.ref_models.list_versions(ws_id)]

    @app.post("/api/v1/sources/{source_id}/match", status_code=201)
    def run_matcher(
        source_id: str,
        payload: RunMatchRequest,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> list[dict[str, Any]]:
        src, store = _require_store_for_source(_c(request), ws_id, source_id)
        assert store.snapshots is not None and store.ref_models is not None
        snap_id = payload.snapshot_id or src.active_snapshot_id
        if not snap_id:
            raise ValidationError("No active snapshot available for this source; run a scan first.")
        snap = store.snapshots.get(ws_id, snap_id, include_objects=True)
        if snap is None:
            raise NotFoundError("Snapshot not found.", details={"snapshot_id": snap_id})
        model = store.ref_models.get_version(ws_id, payload.model_version_id)
        if model is None:
            raise NotFoundError(
                "Reference Model version not found.",
                details={"model_version_id": payload.model_version_id},
            )
        candidates = match_snapshot(
            snap,
            model,
            min_confidence=payload.min_confidence,
            include_views=payload.include_views,
        )
        saved = store.ref_models.save_candidates(candidates)
        return [cand.model_dump(mode="json") for cand in saved]

    @app.get("/api/v1/review-queue")
    def list_review_queue(
        request: Request,
        source_id: str | None = None,
        snapshot_id: str | None = None,
        status: MappingStatus | None = None,
        limit: int = Query(default=200, ge=1, le=500),
        ws_id: str = Depends(_resolve_workspace),
    ) -> list[dict[str, Any]]:
        c = _c(request)
        if c.storage_mode == "in_db":
            if source_id:
                _src, store = _require_store_for_source(c, ws_id, source_id)
                assert store.ref_models is not None
                items = store.ref_models.list_candidates(
                    ws_id, source_id=source_id, snapshot_id=snapshot_id, status=status, limit=limit
                )
                return [i.model_dump(mode="json") for i in items]
            aggregated: list[dict[str, Any]] = []
            for src in _list_sources_raw(c, ws_id):
                try:
                    _fresh, store = _require_store_for_source(c, ws_id, src.id)
                except Exception:
                    continue
                assert store.ref_models is not None
                items = store.ref_models.list_candidates(
                    ws_id, source_id=src.id, snapshot_id=snapshot_id, status=status, limit=limit
                )
                aggregated.extend(i.model_dump(mode="json") for i in items)
            return aggregated[:limit]

        assert c.ref_models is not None
        items = c.ref_models.list_candidates(
            ws_id, source_id=source_id, snapshot_id=snapshot_id, status=status, limit=limit
        )
        return [i.model_dump(mode="json") for i in items]

    @app.post("/api/v1/mappings/{candidate_id}/review")
    def review_mapping(
        candidate_id: str,
        payload: SubmitReviewRequest,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        c = _c(request)
        if c.storage_mode == "in_db":
            for src in _list_sources_raw(c, ws_id):
                try:
                    fresh, store = _require_store_for_source(c, ws_id, src.id)
                except Exception:
                    continue
                assert store.ref_models is not None and store.snapshots is not None
                if store.ref_models.get_candidate(ws_id, candidate_id) is None:
                    continue
                cand, decision = apply_review_decision(
                    repo=store.ref_models,
                    workspace_id=ws_id,
                    candidate_id=candidate_id,
                    reviewer=payload.reviewer,
                    action=payload.action,
                    rationale=payload.rationale,
                    new_concept_id=payload.new_concept_id,
                )
                if isinstance(store, SourceCatalogStore) and fresh.active_snapshot_id:
                    full_snap = store.snapshots.get(ws_id, fresh.active_snapshot_id, include_objects=True)
                    if full_snap is not None:
                        _rebuild_index_for_snapshot(store, ws_id, fresh.id, full_snap)
                return {
                    "candidate": cand.model_dump(mode="json"),
                    "decision": decision.model_dump(mode="json"),
                }
            raise NotFoundError("Mapping candidate not found.", details={"candidate_id": candidate_id})

        assert c.ref_models is not None
        cand, decision = apply_review_decision(
            repo=c.ref_models,
            workspace_id=ws_id,
            candidate_id=candidate_id,
            reviewer=payload.reviewer,
            action=payload.action,
            rationale=payload.rationale,
            new_concept_id=payload.new_concept_id,
        )
        return {
            "candidate": cand.model_dump(mode="json"),
            "decision": decision.model_dump(mode="json"),
        }

    # ── Optional Hot-Swap AI API & Read-Only Chat (Phase 7) ──────────────
    @app.get("/api/v1/ai/config")
    def get_ai_config(
        request: Request,
        _ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        return _ai_manager(request).public_state()

    @app.put("/api/v1/ai/config")
    def update_ai_config(
        payload: dict[str, Any],
        request: Request,
        _ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        mgr = _ai_manager(request)
        try:
            return mgr.update(
                provider=str(payload.get("provider", "builtin")),
                model=payload.get("model"),
                base_url=payload.get("base_url"),
                secret_ref_uri=payload.get("secret_ref_uri"),
                runtime_api_key=payload.get("runtime_api_key"),
                clear_runtime_key=bool(payload.get("clear_runtime_key", False)),
                temperature=float(payload.get("temperature", 0.0)),
                max_rows=int(payload.get("max_rows", 200)),
                enabled=bool(payload.get("enabled", True)),
                priority=int(payload["priority"]) if payload.get("priority") is not None else None,
                activate=bool(payload.get("activate", True)),
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    @app.delete("/api/v1/ai/connections/{provider}")
    def delete_ai_connection(
        provider: str,
        request: Request,
        remove_key: bool = Query(default=False),
        _ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        return _ai_manager(request).remove_connection(provider, remove_key=remove_key)

    @app.post("/api/v1/ai/failover")
    def update_ai_failover(
        payload: dict[str, Any],
        request: Request,
        _ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        return _ai_manager(request).update_failover(
            auto_failover=payload.get("auto_failover"),
            provider=payload.get("provider"),
            direction=payload.get("direction"),
            enabled=payload.get("enabled"),
        )

    @app.post("/api/v1/ai/test")
    def test_ai_provider(
        request: Request,
        _ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        return _ai_manager(request).test_active()

    @app.post("/api/v1/ai/models")
    def list_ai_models(
        payload: dict[str, Any],
        request: Request,
        _ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        try:
            return _ai_manager(request).list_models(
                provider=str(payload.get("provider", "builtin")),
                base_url=payload.get("base_url"),
                secret_ref_uri=payload.get("secret_ref_uri"),
                runtime_api_key=payload.get("runtime_api_key"),
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    @app.post("/api/v1/sources/{source_id}/storage-check")
    def check_source_storage_permissions(
        source_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        """Verify whether the source's internal storage account can initialize ``_udb_*`` tables."""
        from rad_sdb.storage.in_db_manager import check_storage_permissions

        c: AppContainer = request.app.state.container
        cfg: Settings = request.app.state.settings
        if c.storage_mode == "in_db":
            assert c.conn_registry is not None and c.in_db_manager is not None
            src = c.conn_registry.get(ws_id, source_id)
            if src is None:
                raise NotFoundError("Source not found.", details={"source_id": source_id})
            return check_storage_permissions(
                src,
                c.in_db_manager._resolver,
                pg_schema=cfg.metadata_schema_pg,
                allow_sidecar_catalog=cfg.allow_sidecar_catalog,
            )
        return {
            "ready": True,
            "location": cfg.metadata_db_url,
            "family": "separate",
            "storage_mode": "separate",
            "can_read": True,
            "can_create": True,
            "can_write": True,
            "missing_permissions": [],
            "grant_sql": None,
            "detail": "Running in UDB_STORAGE_MODE=separate (local metadata DB; source DB untouched).",
        }

    @app.get("/api/v1/sources/{source_id}/memory")
    def get_source_memory(
        source_id: str,
        request: Request,
        session_id: str = Query(default="default"),
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        src, _store = _require_store_for_source(_c(request), ws_id, source_id)
        turns = _ai_memory(request).get_history(ws_id, src.id, session_id)
        return {
            "source_id": src.id,
            "database_name": src.database_name,
            "session_id": session_id,
            "turn_count": len(turns),
            "turns": [t.model_dump(mode="json") for t in turns],
        }

    @app.get("/api/v1/sources/{source_id}/chats")
    def list_source_chats(
        source_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        ws_id: str = Depends(_resolve_workspace),
    ) -> list[dict[str, Any]]:
        src, store = _require_store_for_source(_c(request), ws_id, source_id)
        if isinstance(store, SourceCatalogStore):
            return store.list_chat_sessions(ws_id, limit=limit)
        return []

    @app.post("/api/v1/sources/{source_id}/chats", status_code=201)
    def create_source_chat(
        source_id: str,
        payload: dict[str, Any],
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        src, store = _require_store_for_source(_c(request), ws_id, source_id)
        title = str(payload.get("title") or "New Chat").strip() or "New Chat"
        sid = payload.get("session_id")
        if isinstance(store, SourceCatalogStore):
            return store.create_chat_session(ws_id, session_id=str(sid) if sid else None, title=title)
        return {"id": str(sid or new_id("chat")), "source_id": src.id, "title": title, "turn_count": 0}

    @app.get("/api/v1/sources/{source_id}/chats/{session_id}")
    def get_source_chat_turns(
        source_id: str,
        session_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        src, store = _require_store_for_source(_c(request), ws_id, source_id)
        if isinstance(store, SourceCatalogStore):
            turns = store.get_chat_session_turns(ws_id, session_id)
            return {"source_id": src.id, "session_id": session_id, "turn_count": len(turns), "turns": turns}
        mem_turns = _ai_memory(request).get_history(ws_id, src.id, session_id)
        return {
            "source_id": src.id,
            "session_id": session_id,
            "turn_count": len(mem_turns),
            "turns": [t.model_dump(mode="json") for t in mem_turns],
        }

    @app.patch("/api/v1/sources/{source_id}/chats/{session_id}")
    def rename_source_chat(
        source_id: str,
        session_id: str,
        payload: dict[str, Any],
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        title = str(payload.get("title") or "").strip()
        if not title:
            raise ValidationError("Chat title must not be empty.")
        src, store = _require_store_for_source(_c(request), ws_id, source_id)
        if isinstance(store, SourceCatalogStore):
            ok = store.rename_chat_session(ws_id, session_id, title)
            if not ok:
                raise NotFoundError("Chat session not found.", details={"session_id": session_id})
        return {"source_id": src.id, "session_id": session_id, "title": title}

    @app.delete("/api/v1/sources/{source_id}/chats/{session_id}")
    def delete_source_chat(
        source_id: str,
        session_id: str,
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        src, store = _require_store_for_source(_c(request), ws_id, source_id)
        _ai_memory(request).clear_session(ws_id, src.id, session_id)
        deleted = True
        if isinstance(store, SourceCatalogStore):
            deleted = store.delete_chat_session(ws_id, session_id)
        return {"deleted": deleted, "source_id": src.id, "session_id": session_id}

    @app.delete("/api/v1/sources/{source_id}/memory")
    def clear_source_memory(
        source_id: str,
        request: Request,
        session_id: str | None = Query(default=None),
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        src, store = _require_store_for_source(_c(request), ws_id, source_id)
        mem = _ai_memory(request)
        if session_id:
            removed = mem.clear_session(ws_id, src.id, session_id)
            if isinstance(store, SourceCatalogStore):
                store.delete_chat_session(ws_id, session_id)
        else:
            removed = mem.clear_source(ws_id, src.id)
            if isinstance(store, SourceCatalogStore):
                store.clear_all_chat_sessions(ws_id)
        return {"source_id": src.id, "session_id": session_id, "cleared_turns": removed}

    def _run_ask_pipeline(
        *,
        request: Request,
        ws_id: str,
        source_id: str,
        payload: dict[str, Any],
        project_ctx: ProjectRuntimeContext | None = None,
    ) -> dict[str, Any]:
        from rad_sdb.agent.executor import execute_read_only_query
        from rad_sdb.agent.memory import ConversationTurn
        from rad_sdb.agent.planner import plan_question

        question = str(payload.get("question", "")).strip()
        if not question:
            raise ValidationError("Question must not be empty.")
        session_id = (
            project_ctx.internal_session_id
            if project_ctx is not None
            else (str(payload.get("session_id") or "default").strip() or "default")
        )
        c = _c(request)
        s: Settings = request.app.state.settings
        src, store = _require_store_for_source(c, ws_id, source_id)
        assert store.snapshots is not None and store.ref_models is not None

        explicit_snap_id = project_ctx.snapshot_id if project_ctx is not None else payload.get("snapshot_id")
        drift_checked = False
        auto_rescanned = False
        if explicit_snap_id:
            snap_cache: SnapshotObjectCache = request.app.state.snapshot_cache
            snap = snap_cache.get(ws_id, src.id, str(explicit_snap_id))
            if snap is None:
                snap = store.snapshots.get(ws_id, str(explicit_snap_id), include_objects=True)
                if snap is not None and snap.source_id == src.id:
                    snap_cache.put(ws_id, src.id, str(explicit_snap_id), snap)
            if snap is None or snap.source_id != src.id:
                raise ValidationError(
                    f"Snapshot '{explicit_snap_id}' does not belong to database '{src.name}'. "
                    "Please switch or refresh snapshots for this connection.",
                    details={"source_id": src.id, "snapshot_id": str(explicit_snap_id)},
                )
        else:
            last_chk = float(request.app.state.drift_checked_at.get(src.id, 0.0))
            ttl_ok = (
                src.active_snapshot_id is not None
                and s.drift_check_ttl_seconds > 0
                and (time.monotonic() - last_chk) < s.drift_check_ttl_seconds
            )
            snap, drift_checked, auto_rescanned = _ensure_fresh_snapshot(
                c,
                src,
                store,
                ws_id=ws_id,
                cfg=s,
                auto_detect=s.auto_detect_schema_drift and not ttl_ok,
            )
            if drift_checked or ttl_ok:
                request.app.state.drift_checked_at[src.id] = (
                    last_chk if ttl_ok and not auto_rescanned else time.monotonic()
                )
            if snap is None:
                raise ValidationError("No active snapshot for this source; run a scan first.")

        model_ver_id = payload.get("model_version_id")
        mappings = store.ref_models.list_candidates(
            ws_id, snapshot_id=snap.id, model_version_id=model_ver_id, limit=500
        )
        if not any(m.status == MappingStatus.APPROVED for m in mappings):
            mappings = store.ref_models.list_candidates(
                ws_id, source_id=src.id, status=MappingStatus.APPROVED, limit=500
            )
            if not model_ver_id and mappings:
                model_ver_id = mappings[0].reference_model_version_id

        mem = _ai_memory(request)
        prior_turns = mem.get_history(ws_id, src.id, session_id)
        # Hydrate memory from connected DB's _udb_chat_turns (survives server restarts!)
        if not prior_turns and isinstance(store, SourceCatalogStore):
            db_turns = store.get_chat_session_turns(ws_id, session_id)
            if db_turns:
                mem.hydrate_session(
                    workspace_id=ws_id,
                    source_id=src.id,
                    session_id=session_id,
                    turns=[
                        ConversationTurn(
                            question=t["question"],
                            normalized_question=t.get("normalized_question", ""),
                            sql=t.get("sql", ""),
                            referenced_tables=tuple(t.get("referenced_tables", ())),
                            summary=t.get("response_summary", ""),
                            snapshot_id=t.get("snapshot_id", ""),
                        )
                        for t in db_turns
                    ],
                )
                prior_turns = mem.get_history(ws_id, src.id, session_id)
        mgr = project_ctx.ai_manager if project_ctx is not None else _ai_manager(request)
        ollama_opt = mgr.is_ollama_optimized()
        ol_profile = mgr.resolve_ollama_profile() if ollama_opt else None
        # Keep standalone internal Ollama questions independent, while allowing compact
        # server-managed follow-up memory for centralized project sessions.
        use_memory = (not ollama_opt) or (project_ctx is not None)
        history_text = (
            mem.format_for_prompt(
                ws_id,
                src.id,
                session_id,
                active_snapshot_id=snap.id,
                max_turns=4 if ollama_opt else 5,
                include_summary=True,
            )
            if use_memory
            else ""
        )
        if project_ctx is not None and project_ctx.rolling_summary:
            prefix_sum = f"Earlier summary: {project_ctx.rolling_summary[:800]}"
            history_text = f"{prefix_sum}\n{history_text}".strip() if history_text else prefix_sum
        followup_tables = (
            mem.recent_tables(ws_id, src.id, session_id, limit_turns=3)
            if use_memory
            else []
        )

        default_ctx_tables = (
            ol_profile.max_context_tables
            if ol_profile is not None
            else (s.ollama_max_context_tables if ollama_opt else s.ai_max_context_tables)
        )
        max_ctx_tables = int(payload.get("max_context_tables") or default_ctx_tables)
        max_ctx_tables = max(1, min(max_ctx_tables, 30))
        ctx_max_chars = (
            ol_profile.max_context_chars
            if ol_profile is not None
            else (s.ollama_max_context_chars if ollama_opt else s.ai_max_context_chars)
        )
        req_max_rows = (
            project_ctx.max_rows
            if project_ctx is not None
            else (int(payload["max_rows"]) if payload.get("max_rows") else None)
        )
        if req_max_rows is not None:
            req_max_rows = max(1, min(req_max_rows, 500))

        sql_policy = project_ctx.sql_policy if project_ctx is not None else None
        ranked_names: list[str] = []
        # 1. Exact whole-word table name matches in the user's question ALWAYS come first
        q_low = question.lower()
        exact_hits = sorted(
            (
                obj.name
                for obj in snap.objects
                if len(obj.name) >= 3
                and (sql_policy is None or sql_policy.is_table_allowed(obj.name, obj.schema_name))
                and re.search(rf"(?<![a-z0-9_]){re.escape(obj.name.lower())}(?![a-z0-9_])", q_low)
            ),
            key=lambda n: (-len(n), n),
        )
        for nm in exact_hits:
            if nm not in ranked_names and len(ranked_names) < max_ctx_tables:
                ranked_names.append(nm)
        # 2. Fill remaining context budget from _udb_search_index
        if isinstance(store, SourceCatalogStore) and len(ranked_names) < max_ctx_tables:
            tokens = extract_query_tokens(question)
            if tokens:
                hits = store.search_object_ids_for_tokens(
                    ws_id, snap.id, tokens, limit=max_ctx_tables
                )
                for name, _score in hits:
                    if sql_policy is not None and not sql_policy.is_table_allowed(name):
                        continue
                    if name not in ranked_names and len(ranked_names) < max_ctx_tables:
                        ranked_names.append(name)
        # Keep tables from recent turns for non-Ollama follow-ups only
        for ft in followup_tables:
            if sql_policy is not None and not sql_policy.is_table_allowed(ft):
                continue
            if ft not in ranked_names and len(ranked_names) < max_ctx_tables:
                ranked_names.append(ft)

        # Fresh context per Ollama question (zero cached context/responses)
        ctx = build_context_packet(
            snap,
            mappings,
            reference_model_version_id=model_ver_id,
            question=question,
            ranked_table_names=ranked_names or None,
            max_tables=max_ctx_tables,
            max_chars=ctx_max_chars,
            include_bridge_tables=ollama_opt,
            sql_policy=sql_policy,
        )
        plan = plan_question(
            question=question,
            snapshot=snap,
            context=ctx,
            ai_manager=mgr,
            dialect=src.provider.value,
            database_name=src.database_name,
            session_id=session_id,
            conversation_history=history_text,
            memory_turns_used=len(prior_turns) if use_memory else 0,
            max_rows_override=req_max_rows,
            sql_policy=sql_policy,
        )
        plan = plan.model_copy(
            update={"drift_checked": drift_checked, "auto_rescanned": auto_rescanned}
        )
        if plan.clarifying_question or plan.error:
            if plan.clarifying_question:
                mem.record_turn(
                    workspace_id=ws_id,
                    source_id=src.id,
                    session_id=session_id,
                    turn=ConversationTurn(
                        question=question,
                        normalized_question=plan.normalized_question or question,
                        sql="",
                        referenced_tables=tuple(t.qualified_name.split(".")[-1] for t in ctx.tables[:3]),
                        summary=f"Asked clarification: {plan.clarifying_question}",
                        snapshot_id=snap.id,
                    ),
                )
            return plan.model_dump(mode="json")
        if plan.direct_reply and not plan.sql:
            mem.record_turn(
                workspace_id=ws_id,
                source_id=src.id,
                session_id=session_id,
                turn=ConversationTurn(
                    question=question,
                    normalized_question=plan.normalized_question or question,
                    sql="",
                    referenced_tables=(),
                    summary=plan.direct_reply,
                    snapshot_id=snap.id,
                ),
            )
            out = plan.model_dump(mode="json")
            if isinstance(store, SourceCatalogStore) and not (project_ctx is not None and project_ctx.skip_turn_persist):
                saved_meta = store.save_chat_turn(
                    ws_id,
                    session_id,
                    question=question,
                    normalized_question=plan.normalized_question or question,
                    intent=plan.intent,
                    sql="",
                    referenced_tables=(),
                    response_summary=plan.direct_reply,
                    structured_output=plan.structured_output,
                    summary_source=plan.summary_source,
                    provider_used=plan.provider_used,
                    model_used=plan.model_used,
                    snapshot_id=snap.id,
                    input_tokens=plan.input_tokens,
                    output_tokens=plan.output_tokens,
                    tokens_per_sec=plan.tokens_per_sec,
                    duration_ms=plan.duration_ms,
                    tokens_saved_pct=plan.tokens_saved_pct,
                    reasoning_steps=list(plan.reasoning_steps),
                )
                out["session_title"] = saved_meta["session_title"]
            return out
        if not plan.sql:
            return plan.model_dump(mode="json")

        try:
            from rad_sdb.agent.formatter import (
                format_structured_result,
                should_use_ai_summary,
                summarize_result_with_ai,
            )

            effective_rows = req_max_rows or mgr.config.max_rows
            cols, rows = execute_read_only_query(
                src,
                plan.sql,
                max_rows=effective_rows,
                timeout_seconds=s.sql_query_timeout_seconds,
                allowed_file_dir=s.secret_files_dir,
                secret_vault=request.app.state.secret_vault,
            )
            is_truncated = len(rows) >= effective_rows and not (len(rows) == 1 and len(cols) == 1)
            structured, code_summary = format_structured_result(
                plan.normalized_question or question,
                cols,
                rows,
                truncated=is_truncated,
                max_rows_limit=effective_rows,
            )
            extra_steps = [
                f"Stage 3 (Execute + Structure): read-only query returned {len(rows)} row(s)"
                f"{' (truncated at limit)' if is_truncated else ''}; formatted as '{structured.get('kind', 'table')}' in deterministic code."
            ]
            total_llm_calls = plan.llm_calls
            want_ai_sum = bool(payload.get("ai_summarize", False)) and not s.disable_row_sharing
            if want_ai_sum and ollama_opt:
                needs_llm, gate_reason = should_use_ai_summary(
                    plan.normalized_question or question,
                    structured,
                    row_count=len(rows),
                    truncated=is_truncated,
                )
                if needs_llm:
                    summary, summary_source = summarize_result_with_ai(
                        normalized_question=plan.normalized_question or question,
                        structured_output=structured,
                        columns=cols,
                        rows=rows,
                        ai_manager=mgr,
                        fallback_summary=code_summary,
                        truncated=is_truncated,
                        disable_row_sharing=s.disable_row_sharing,
                        mask_pii=s.mask_pii_for_ai,
                    )
                    if summary_source == "ai":
                        total_llm_calls += 1
                    extra_steps.append(f"Stage 4 (Summarize): '{summary_source}' summary ({gate_reason}).")
                else:
                    summary, summary_source = code_summary, "code"
                    extra_steps.append(f"Stage 4 (Summarize): skipped extra Ollama call ({gate_reason}).")
            elif want_ai_sum:
                summary, summary_source = summarize_result_with_ai(
                    normalized_question=plan.normalized_question or question,
                    structured_output=structured,
                    columns=cols,
                    rows=rows,
                    ai_manager=mgr,
                    fallback_summary=code_summary,
                    truncated=is_truncated,
                    disable_row_sharing=s.disable_row_sharing,
                    mask_pii=s.mask_pii_for_ai,
                )
                if summary_source == "ai":
                    total_llm_calls += 1
                extra_steps.append(f"Stage 4 (Summarize): summary generated by '{summary_source}'.")
            else:
                summary, summary_source = code_summary, "code"
                note = " (row sharing disabled by server policy)" if s.disable_row_sharing else ""
                extra_steps.append(f"Stage 4 (Summarize): generated dynamically in code (zero raw rows sent to AI){note}.")

            mem.record_turn(
                workspace_id=ws_id,
                source_id=src.id,
                session_id=session_id,
                turn=ConversationTurn(
                    question=question,
                    normalized_question=plan.normalized_question or question,
                    sql=plan.sql,
                    referenced_tables=plan.validation.referenced_tables if plan.validation else (),
                    summary=summary,
                    snapshot_id=snap.id,
                ),
            )
            final = plan.model_copy(
                update={
                    "columns": cols,
                    "rows": rows,
                    "row_count": len(rows),
                    "response_summary": summary,
                    "structured_output": structured,
                    "summary_source": summary_source,
                    "llm_calls": total_llm_calls,
                    "reasoning_steps": tuple(plan.reasoning_steps) + tuple(extra_steps),
                }
            )
            out = final.model_dump(mode="json")
            if isinstance(store, SourceCatalogStore) and not (project_ctx is not None and project_ctx.skip_turn_persist):
                saved_meta = store.save_chat_turn(
                    ws_id,
                    session_id,
                    question=question,
                    normalized_question=final.normalized_question or question,
                    intent=final.intent,
                    sql=final.sql,
                    referenced_tables=final.validation.referenced_tables if final.validation else (),
                    response_summary=summary,
                    structured_output=structured,
                    summary_source=summary_source,
                    provider_used=final.provider_used,
                    model_used=final.model_used,
                    snapshot_id=snap.id,
                    input_tokens=final.input_tokens,
                    output_tokens=final.output_tokens,
                    tokens_per_sec=final.tokens_per_sec,
                    duration_ms=final.duration_ms,
                    tokens_saved_pct=final.tokens_saved_pct,
                    reasoning_steps=list(final.reasoning_steps),
                )
                out["session_title"] = saved_meta["session_title"]
            return out
        except Exception as exc:
            final = plan.model_copy(update={"error": f"Read-only execution failed: {exc}"})
            return final.model_dump(mode="json")

    @app.post("/api/v1/sources/{source_id}/ask")
    def ask_source(
        source_id: str,
        payload: dict[str, Any],
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        return _run_ask_pipeline(
            request=request,
            ws_id=ws_id,
            source_id=source_id,
            payload=payload,
            project_ctx=None,
        )

    def _execute_readonly_sql_impl(
        source_id: str,
        *,
        sql: str,
        ws_id: str,
        max_rows: int = 50,
        snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        from rad_sdb.agent.executor import execute_read_only_query
        from rad_sdb.agent.sql_guard import validate_read_only_sql

        raw_sql = (sql or "").strip()
        if not raw_sql:
            raise ValidationError("SQL query must not be empty.")
        capped_rows = max(1, min(int(max_rows or 50), 200))
        c = app.state.container
        s: Settings = app.state.settings
        src, store = _require_store_for_source(c, ws_id, source_id)
        assert store.snapshots is not None

        if snapshot_id:
            snap = store.snapshots.get(ws_id, str(snapshot_id), include_objects=True)
            if snap is None or snap.source_id != src.id:
                raise ValidationError(
                    f"Snapshot '{snapshot_id}' does not belong to database '{src.name}'.",
                    details={"source_id": src.id, "snapshot_id": str(snapshot_id)},
                )
        else:
            snap, _dc, _ar = _ensure_fresh_snapshot(
                c,
                src,
                store,
                ws_id=ws_id,
                cfg=s,
                auto_detect=False,
            )
            if snap is None:
                raise ValidationError("No active snapshot for this source; run a scan first.")

        val = validate_read_only_sql(
            raw_sql,
            snap,
            dialect=resolve_sqlglot_dialect(src.provider.value, src.extra_options),
            max_rows=capped_rows,
        )
        if not val.valid:
            return {
                "valid": False,
                "blocked": True,
                "sql": raw_sql,
                "reasons": list(val.reasons),
                "ast_checks": list(val.ast_checks),
                "pinned_snapshot_id": snap.id,
                "columns": [],
                "rows": [],
                "row_count": 0,
            }

        cols, rows = execute_read_only_query(
            src,
            val.normalized_sql,
            max_rows=capped_rows,
            timeout_seconds=s.sql_query_timeout_seconds,
            allowed_file_dir=s.secret_files_dir,
            secret_vault=app.state.secret_vault,
        )
        return {
            "valid": True,
            "blocked": False,
            "sql": val.normalized_sql,
            "reasons": [],
            "ast_checks": list(val.ast_checks),
            "referenced_tables": list(val.referenced_tables),
            "limit_applied": val.limit_applied,
            "pinned_snapshot_id": snap.id,
            "columns": cols,
            "rows": rows,
            "row_count": len(rows),
        }

    @app.post("/api/v1/sources/{source_id}/sql")
    def execute_readonly_sql_endpoint(
        source_id: str,
        payload: dict[str, Any],
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        return _execute_readonly_sql_impl(
            source_id,
            sql=str(payload.get("sql", "")),
            ws_id=ws_id,
            max_rows=int(payload.get("max_rows", 50)),
            snapshot_id=(str(payload["snapshot_id"]) if payload.get("snapshot_id") else None),
        )

    # ── MCP Server (Streamable HTTP at /mcp) & Tools Catalog API ─────────
    from rad_sdb.apps.mcp.server import (
        MCPCallLog,
        MCPCatalogError,
        build_mcp_server,
        dispatch_mcp_tool,
        get_mcp_catalog,
        is_mcp_sdk_available,
    )

    mcp_call_log = MCPCallLog()
    app.state.mcp_call_log = mcp_call_log

    class _InProcessMCPBackend:
        """Direct in-process MCP backend avoiding self-HTTP calls inside FastAPI."""

        def __init__(self, ws_id: str) -> None:
            self._ws = ws_id

        def _snap_id(self, source_id: str, snapshot_id: str) -> tuple[DataSource, Any, str]:
            src, store = _require_store_for_source(app.state.container, self._ws, source_id)
            if snapshot_id:
                return src, store, snapshot_id
            if not src.active_snapshot_id:
                raise MCPCatalogError(
                    f"Database '{src.name}' has no active snapshot yet. Run a scan first."
                )
            return src, store, src.active_snapshot_id

        def list_databases(self) -> list[dict[str, Any]]:
            c = app.state.container
            s: Settings = app.state.settings
            out: list[dict[str, Any]] = []
            for src in _list_sources_raw(c, self._ws):
                if c.storage_mode == "in_db":
                    drift = "pending"
                    hydrated = src
                    try:
                        store = c.in_db_manager.get_store(src)
                        hydrated = store.sources.get(self._ws, src.id) or src
                        if store.get_fingerprint(self._ws) is not None or hydrated.active_snapshot_id:
                            drift = "synced"
                    except Exception:
                        drift = "unreachable"
                    out.append(_source_payload(hydrated, s, drift_status=drift))
                else:
                    out.append(_source_payload(src, s, drift_status="separate"))
            return out

        def get_database_overview(self) -> dict[str, Any]:
            class _FakeReq:
                def __init__(self, a: FastAPI) -> None:
                    self.app = a

            return workspace_overview(_FakeReq(app), ws_id=self._ws)  # type: ignore[arg-type]

        def list_tables(
            self,
            source_id: str,
            *,
            search: str = "",
            schema_name: str = "",
            limit: int = 50,
            snapshot_id: str = "",
        ) -> dict[str, Any]:
            _src, store, sid = self._snap_id(source_id, snapshot_id)
            assert store.snapshots is not None
            items, total = store.snapshots.list_objects(
                self._ws,
                sid,
                search=search or None,
                schema_name=schema_name or None,
                limit=max(1, min(limit, 200)),
                offset=0,
            )
            return {
                "snapshot_id": sid,
                "total": total,
                "items": [o.model_dump(mode="json") for o in items],
            }

        def describe_table(
            self,
            source_id: str,
            table_name: str,
            *,
            snapshot_id: str = "",
        ) -> dict[str, Any]:
            _src, store, sid = self._snap_id(source_id, snapshot_id)
            assert store.snapshots is not None
            items, _total = store.snapshots.list_objects(
                self._ws, sid, search=table_name, limit=50, offset=0
            )
            target = table_name.lower()
            exact = next(
                (
                    o
                    for o in items
                    if o.name.lower() == target
                    or f"{o.schema_name}.{o.name}".lower() == target
                ),
                None,
            )
            if exact is None:
                raise MCPCatalogError(f"Table '{table_name}' not found in snapshot '{sid}'.")
            return exact.model_dump(mode="json")

        def search_metadata(
            self,
            source_id: str,
            query: str,
            *,
            limit: int = 25,
            snapshot_id: str = "",
        ) -> list[dict[str, Any]]:
            _src, store, sid = self._snap_id(source_id, snapshot_id)
            assert store.snapshots is not None and store.ref_models is not None
            snap = store.snapshots.get(self._ws, sid, include_objects=True)
            if snap is None:
                raise NotFoundError("Snapshot not found.", details={"snapshot_id": sid})
            mappings = store.ref_models.list_candidates(
                self._ws, snapshot_id=sid, status=MappingStatus.APPROVED, limit=500
            )
            return [
                h.model_dump(mode="json")
                for h in search_catalog(snap, query, mappings=mappings, limit=max(1, min(limit, 100)))
            ]

        def get_relationships(self, source_id: str, *, snapshot_id: str = "") -> dict[str, Any]:
            _src, store, sid = self._snap_id(source_id, snapshot_id)
            assert store.snapshots is not None
            snap = store.snapshots.get(self._ws, sid, include_objects=True)
            if snap is None:
                raise NotFoundError("Snapshot not found.", details={"snapshot_id": sid})
            return build_join_graph(snap).model_dump(mode="json")

        def get_schema_diff(
            self,
            source_id: str,
            *,
            base_snapshot_id: str = "",
            target_snapshot_id: str = "",
        ) -> dict[str, Any]:
            _src, store = _require_store_for_source(app.state.container, self._ws, source_id)
            assert store.snapshots is not None
            if not base_snapshot_id or not target_snapshot_id:
                snaps = store.snapshots.list_by_source(self._ws, source_id, limit=10)
                if len(snaps) < 2:
                    raise MCPCatalogError(
                        "At least two snapshots are required to compute a schema diff."
                    )
                target_snapshot_id = target_snapshot_id or snaps[0].id
                base_snapshot_id = base_snapshot_id or snaps[1].id
            base = store.snapshots.get(self._ws, base_snapshot_id, include_objects=True)
            target = store.snapshots.get(self._ws, target_snapshot_id, include_objects=True)
            if base is None or target is None:
                raise NotFoundError("One or both snapshots not found.")
            return diff_snapshots(base, target).model_dump(mode="json")

        def get_trusted_context(
            self,
            source_id: str,
            *,
            question: str = "",
            max_tables: int = 8,
            snapshot_id: str = "",
        ) -> dict[str, Any]:
            _src, store, sid = self._snap_id(source_id, snapshot_id)
            assert store.snapshots is not None and store.ref_models is not None
            snap = store.snapshots.get(self._ws, sid, include_objects=True)
            if snap is None:
                raise NotFoundError("Snapshot not found.", details={"snapshot_id": sid})
            mappings = store.ref_models.list_candidates(
                self._ws, snapshot_id=sid, limit=500
            )
            ranked: list[str] = []
            if question and isinstance(store, SourceCatalogStore):
                tokens = extract_query_tokens(question)
                if tokens:
                    ranked = [
                        n
                        for n, _sc in store.search_object_ids_for_tokens(
                            self._ws, sid, tokens, limit=max_tables
                        )
                    ]
            return build_context_packet(
                snap,
                mappings,
                question=question or None,
                ranked_table_names=ranked or None,
                max_tables=max(1, min(max_tables, 30)),
                max_chars=app.state.settings.ai_max_context_chars,
            ).model_dump(mode="json")

        def list_semantic_mappings(
            self,
            *,
            source_id: str = "",
            status: str = "",
            snapshot_id: str = "",
        ) -> list[dict[str, Any]]:
            c = app.state.container
            parsed_status = MappingStatus(status) if status else None
            if source_id:
                _src, store = _require_store_for_source(c, self._ws, source_id)
                assert store.ref_models is not None
                rows = store.ref_models.list_candidates(
                    self._ws,
                    source_id=source_id,
                    snapshot_id=snapshot_id or None,
                    status=parsed_status,
                    limit=500,
                )
                return [r.model_dump(mode="json") for r in rows]
            if c.storage_mode == "in_db":
                collected: list[dict[str, Any]] = []
                for src in _list_sources_raw(c, self._ws):
                    try:
                        store = c.in_db_manager.get_store(src)
                    except Exception:
                        continue
                    for r in store.ref_models.list_candidates(
                        self._ws,
                        source_id=src.id,
                        snapshot_id=snapshot_id or None,
                        status=parsed_status,
                        limit=200,
                    ):
                        collected.append(r.model_dump(mode="json"))
                return collected
            assert c.ref_models is not None
            return [
                r.model_dump(mode="json")
                for r in c.ref_models.list_candidates(
                    self._ws,
                    snapshot_id=snapshot_id or None,
                    status=parsed_status,
                    limit=500,
                )
            ]

        def execute_readonly_sql(
            self,
            source_id: str,
            sql: str,
            *,
            max_rows: int = 50,
            snapshot_id: str = "",
        ) -> dict[str, Any]:
            return _execute_readonly_sql_impl(
                source_id,
                sql=sql,
                ws_id=self._ws,
                max_rows=max_rows,
                snapshot_id=snapshot_id or None,
            )

        def ask_database(
            self,
            source_id: str,
            question: str,
            *,
            session_id: str = "mcp",
            max_rows: int = 50,
            ai_summarize: bool = False,
            snapshot_id: str = "",
        ) -> dict[str, Any]:
            class _FakeReq:
                def __init__(self, a: FastAPI) -> None:
                    self.app = a

            body: dict[str, Any] = {
                "question": question,
                "session_id": session_id,
                "max_rows": max_rows,
                "ai_summarize": ai_summarize,
            }
            if snapshot_id:
                body["snapshot_id"] = snapshot_id
            return ask_source(source_id, body, _FakeReq(app), ws_id=self._ws)  # type: ignore[arg-type]

    if is_mcp_sdk_available():
        from .auth import authenticate_token

        default_mcp_backend = _InProcessMCPBackend(cfg.default_workspace_id)
        mcp_srv = build_mcp_server(
            default_mcp_backend,
            call_log=mcp_call_log,
            transport_label="streamable-http",
            stateless_http=True,
            streamable_http_path="/",
            json_response=True,
        )
        raw_mcp_app = mcp_srv.streamable_http_app()

        class _MCPAuthMiddleware:
            """ASGI wrapper enforcing UDB_API_TOKENS bearer auth on /mcp when configured."""

            def __init__(self, inner_app: Any) -> None:
                self._inner = inner_app

            async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
                if scope.get("type") == "http":
                    headers = {
                        k.decode("latin-1").lower(): v.decode("latin-1")
                        for k, v in (scope.get("headers") or ())
                    }
                    # Let browsers visiting GET /mcp/ render the Django MCP Tools UI page
                    if (
                        scope.get("method") == "GET"
                        and "text/html" in headers.get("accept", "").lower()
                        and app.state.dashboard_wsgi is not None
                    ):
                        ui_scope = dict(scope)
                        ui_scope["root_path"] = ""
                        ui_scope["path"] = "/mcp/"
                        ui_scope["raw_path"] = b"/mcp/"
                        await app.state.dashboard_wsgi(ui_scope, receive, send)
                        return
                    token_map = app.state.token_map
                    if not token_map:
                        if cfg.environment.lower() == "prod" or not cfg.allow_local_no_auth:
                            resp = JSONResponse(
                                status_code=401,
                                content={
                                    "error": {
                                        "code": "unauthorized",
                                        "message": "API authentication is required for /mcp (configure UDB_API_TOKENS or set UDB_ALLOW_LOCAL_NO_AUTH=true for local dev).",
                                    }
                                },
                            )
                            await resp(scope, receive, send)
                            return
                    else:
                        auth_hdr = headers.get("authorization", "")
                        token = (
                            auth_hdr.split(" ", 1)[1].strip()
                            if auth_hdr.lower().startswith("bearer ")
                            else ""
                        )
                        principal = authenticate_token(token_map, token) if token else None
                        if principal is None:
                            resp = JSONResponse(
                                status_code=401,
                                content={
                                    "error": {
                                        "code": "unauthorized",
                                        "message": "Valid Bearer token required for /mcp.",
                                    }
                                },
                            )
                            await resp(scope, receive, send)
                            return
                        ws_req = headers.get("x-workspace-id") or cfg.default_workspace_id
                        if "*" not in principal.workspace_ids and ws_req not in principal.workspace_ids:
                            resp = JSONResponse(
                                status_code=403,
                                content={
                                    "error": {
                                        "code": "cross_workspace_access",
                                        "message": "Principal does not have access to this workspace.",
                                    }
                                },
                            )
                            await resp(scope, receive, send)
                            return
                await self._inner(scope, receive, send)

        app.mount("/mcp", _MCPAuthMiddleware(raw_mcp_app))
        mcp_holder["server"] = mcp_srv
        mcp_holder["mounted"] = True

    @app.get("/api/v1/mcp/info")
    def mcp_info(
        request: Request,
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        base_url = str(request.base_url).rstrip("/")
        return get_mcp_catalog(
            api_base_url=base_url,
            workspace_id=ws_id,
            project_root=str(Path.cwd()),
            recent_calls=mcp_call_log.list_recent(),
            http_mounted=bool(mcp_holder["mounted"]),
        )

    @app.post("/api/v1/mcp/tools/call")
    def mcp_tools_call(
        payload: dict[str, Any],
        ws_id: str = Depends(_resolve_workspace),
    ) -> dict[str, Any]:
        import time as _time

        tool_name = str(payload.get("tool_name") or "").strip()
        arguments = payload.get("arguments") or {}
        if not tool_name:
            raise ValidationError("tool_name is required.")
        if not isinstance(arguments, dict):
            raise ValidationError("arguments must be a JSON object.")
        backend = _InProcessMCPBackend(ws_id)
        t0 = _time.perf_counter()
        try:
            result = dispatch_mcp_tool(
                backend,
                tool_name,
                arguments,
                call_log=mcp_call_log,
                transport="playground",
            )
            return {
                "ok": True,
                "tool_name": tool_name,
                "duration_ms": round((_time.perf_counter() - t0) * 1000.0, 2),
                "result": result,
            }
        except MCPCatalogError as exc:
            raise ValidationError(str(exc)) from exc

    # ── Multi-Project External Integrations (Admin + /v1 Runtime) ────────
    _proj_admin_router, _proj_runtime_router = build_project_routers(
        require_store_for_source=_require_store_for_source,
        list_sources_raw=_list_sources_raw,
        get_global_ai_manager=_ai_manager,
        run_ask_pipeline=_run_ask_pipeline,
        get_ai_memory=_ai_memory,
    )
    app.include_router(_proj_admin_router)
    app.include_router(_proj_runtime_router)

    return app
