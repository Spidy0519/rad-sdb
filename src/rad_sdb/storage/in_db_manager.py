"""Co-located in-database metadata catalog manager, drift tracker, and SQL search index."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, delete, func, or_, select, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError

from rad_sdb.core.db_providers import (
    get_provider_spec,
    resolve_engine_family,
    validate_database_host,
)
from rad_sdb.core.errors import CrossWorkspaceAccessError, NotFoundError, ValidationError
from rad_sdb.core.ids import new_id
from rad_sdb.core.paths import ensure_rad_home
from rad_sdb.core.secrets import SecretRef, SecretResolver
from rad_sdb.metadata.models import CatalogSnapshot, DataSource, Workspace
from rad_sdb.reference_model.models import MappingCandidate, MappingStatus

from .database import MetadataDatabase
from .models import (
    ChatSessionRow,
    ChatTurnRow,
    MemoryContextRow,
    MemorySummaryRow,
    SchemaFingerprintRow,
    SearchIndexRow,
)
from .repositories import (
    SQLDataSourceRepository,
    SQLDiffRepository,
    SQLReferenceModelRepository,
    SQLScanJobRepository,
    SQLScanRunRepository,
    SQLSnapshotRepository,
    SQLWorkspaceRepository,
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOP = frozenset({"the", "and", "for", "of", "in", "to", "a", "an", "id", "by"})


def _uses_sidecar_catalog(source: DataSource) -> bool:
    """Return True for warehouses/document/custom dialects kept in a read-only local sidecar."""
    spec = get_provider_spec(source.provider.value)
    family = resolve_engine_family(source.provider.value, source.extra_options)
    return (spec is not None and spec.metadata_storage == "sidecar_readonly_catalog") or family not in (
        "sqlite",
        "mysql",
        "postgres",
        "mssql",
    )


def build_in_db_url(
    source: DataSource,
    resolver: SecretResolver,
    *,
    pg_schema: str = "udb_meta",
    allow_sidecar_catalog: bool = False,
) -> str | URL:
    """Build a write-capable URL targeting the source DB for ``_udb_*`` tables.

    Non-relational/cloud-warehouse sources (MongoDB, Snowflake, Databricks, unsupported
    custom dialects) do NOT silently fall back to local SQLite sidecar files — they
    require explicit opt-in via ``allow_sidecar_catalog=True`` or
    ``extra_options['allow_sidecar_catalog'] = True``.
    """
    spec = get_provider_spec(source.provider.value)
    family = resolve_engine_family(source.provider.value, source.extra_options)
    if _uses_sidecar_catalog(source):
        opts_sc = source.extra_options or {}
        if not (allow_sidecar_catalog or bool(opts_sc.get("allow_sidecar_catalog", False))):
            raise ValidationError(
                f"Provider '{source.provider.value}' (engine family '{family}') cannot host "
                "relational _udb_* metadata and chat tables directly inside the connected database. "
                "No separate SQLite database was created automatically. "
                "To explicitly allow a local sidecar catalog for this source, set "
                "extra_options.allow_sidecar_catalog=true or UDB_ALLOW_SIDECAR_CATALOG=true.",
                details={"source_id": source.id, "provider": source.provider.value, "family": family},
            )
        rad_dir = ensure_rad_home() / "catalogs"
        rad_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", source.id)
        return f"sqlite:///{(rad_dir / f'{safe_id}.db').as_posix()}"

    if family == "sqlite":
        path = Path(source.database_name).expanduser().resolve()
        return f"sqlite:///{path.as_posix()}"

    opts = source.extra_options or {}
    # Optional dedicated least-privilege writer credential for _udb_* tables ONLY
    # (keeps business data discovery & AI query execution strictly on the read-only account).
    storage_user = str(opts.get("storage_username") or "").strip() or source.username
    storage_sref_raw = str(opts.get("storage_secret_ref") or "").strip()
    storage_sref = SecretRef(uri=storage_sref_raw) if storage_sref_raw else source.secret_ref
    password = resolver.resolve(storage_sref)
    host = validate_database_host(source.host or "127.0.0.1")
    if family == "mysql":
        return URL.create(
            drivername="mysql+pymysql",
            username=storage_user,
            password=password,
            host=host,
            port=source.port or (spec.default_port if spec else 3306) or 3306,
            database=source.database_name,
        )
    if family == "postgres":
        q: dict[str, str] = {"options": f"-csearch_path={pg_schema},public"}
        ssl_mode = str(opts.get("ssl_mode") or (spec.default_ssl_mode if spec else "") or "").strip()
        if ssl_mode:
            q["sslmode"] = ssl_mode
        if opts.get("ssl_ca_path"):
            q["sslrootcert"] = str(opts["ssl_ca_path"]).strip()
        return URL.create(
            drivername="postgresql+psycopg",
            username=storage_user,
            password=password,
            host=host,
            port=source.port or (spec.default_port if spec else 5432) or 5432,
            database=source.database_name,
            query=q,
        )
    if family == "mssql":
        driver = str(opts.get("odbc_driver") or "ODBC Driver 17 for SQL Server")
        trust_cert = "yes" if opts.get("trust_server_certificate") is True else "no"
        q_ms: dict[str, str] = {"driver": driver, "TrustServerCertificate": trust_cert}
        ssl_mode = str(opts.get("ssl_mode") or "").strip().lower()
        if ssl_mode in ("encrypt", "strict", "require", "required"):
            q_ms["Encrypt"] = "yes"
        return URL.create(
            drivername="mssql+pyodbc",
            username=storage_user,
            password=password,
            host=host,
            port=source.port or (spec.default_port if spec else 1433) or 1433,
            database=source.database_name,
            query=q_ms,
        )
    raise ValueError(f"Unsupported provider: {source.provider}")


def _grant_template_for_family(family: str, db_name: str, username: str, pg_schema: str) -> str:
    safe_db = db_name or "<database>"
    safe_user = username or "<rad_storage_user>"
    if family == "mysql":
        return (
            f"GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, INDEX, ALTER "
            f"ON `{safe_db}`.`_udb_%` TO '{safe_user}'@'localhost'; FLUSH PRIVILEGES;"
        )
    if family == "postgres":
        return (
            f'CREATE SCHEMA IF NOT EXISTS "{pg_schema}" AUTHORIZATION "{safe_user}"; '
            f'GRANT USAGE, CREATE ON SCHEMA "{pg_schema}" TO "{safe_user}";'
        )
    if family == "mssql":
        return (
            f"GRANT CREATE TABLE TO [{safe_user}]; "
            f"GRANT SELECT, INSERT, UPDATE, DELETE, ALTER ON SCHEMA::[{pg_schema}] TO [{safe_user}];"
        )
    return "Ensure the storage account can read/write internal _udb_* tables."


def check_storage_permissions(
    source: DataSource,
    resolver: SecretResolver,
    *,
    pg_schema: str = "udb_meta",
    allow_sidecar_catalog: bool = False,
) -> dict[str, Any]:
    """Validate whether ``source``'s internal storage account can initialize ``_udb_*`` tables.

    Never touches business tables and never silently falls back to another database.
    """
    family = resolve_engine_family(source.provider.value, source.extra_options)
    opts = source.extra_options or {}
    storage_user = str(opts.get("storage_username") or source.username or "").strip()
    location = format_metadata_location(source, pg_schema=pg_schema)
    grant_sql = _grant_template_for_family(family, source.database_name, storage_user, pg_schema)
    missing: list[str] = []
    can_create = False
    can_read = False
    can_write = False
    detail = ""
    if _uses_sidecar_catalog(source):
        opted_in = allow_sidecar_catalog or bool(opts.get("allow_sidecar_catalog", False))
        return {
            "ready": opted_in,
            "location": location if opted_in else "none (in-DB relational tables unsupported)",
            "family": family,
            "storage_user": storage_user or None,
            "uses_dedicated_storage_credential": False,
            "can_read": opted_in,
            "can_create": opted_in,
            "can_write": opted_in,
            "missing_permissions": [] if opted_in else ["IN_DB_RELATIONAL_TABLES"],
            "grant_sql": None,
            "detail": (
                "Explicitly opted into local sidecar catalog (~/.rad/catalogs)."
                if opted_in
                else f"Provider '{source.provider.value}' cannot host relational _udb_* tables directly. "
                "Set extra_options.allow_sidecar_catalog=true or UDB_ALLOW_SIDECAR_CATALOG=true to opt in explicitly."
            ),
        }
    if family == "sqlite":
        path = Path(source.database_name).expanduser().resolve()
        parent_writable = path.parent.exists() and path.parent.is_dir()
        if path.exists():
            import os

            writable = os.access(path, os.W_OK)
            can_read = os.access(path, os.R_OK)
            can_write = writable
            can_create = writable
            if not writable:
                missing.extend(["CREATE", "INSERT", "UPDATE", "DELETE"])
                detail = f"SQLite file '{path.name}' is read-only."
        else:
            can_read = can_write = can_create = parent_writable
            if not parent_writable:
                missing.append("FILE_WRITE")
                detail = f"Directory '{path.parent}' is not writable."
    else:
        db_url = build_in_db_url(source, resolver, pg_schema=pg_schema)
        probe_db = MetadataDatabase(db_url)
        try:
            with probe_db.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                can_read = True
                if family == "mysql":
                    grants = [str(r[0]) for r in conn.execute(text("SHOW GRANTS FOR CURRENT_USER()")).fetchall()]
                    joined = " ".join(grants).upper()
                    has_all = "ALL PRIVILEGES" in joined
                    can_create = has_all or "CREATE" in joined
                    can_write = has_all or all(p in joined for p in ("INSERT", "UPDATE", "DELETE"))
                    if not can_create:
                        missing.append("CREATE")
                    if not can_write:
                        missing.extend(p for p in ("INSERT", "UPDATE", "DELETE") if p not in joined)
                elif family == "postgres":
                    can_create = bool(
                        conn.execute(
                            text("SELECT has_database_privilege(current_user, current_database(), 'CREATE')")
                        ).scalar()
                    )
                    can_write = can_create
                    if not can_create:
                        missing.extend(["CREATE", "USAGE"])
                else:
                    can_create = can_write = True
        except Exception as exc:
            detail = str(exc)[:300]
            missing.append("CONNECT")
        finally:
            probe_db.dispose()

    ready = can_read and can_create and can_write and not missing
    return {
        "ready": ready,
        "location": location,
        "family": family,
        "storage_user": storage_user or None,
        "uses_dedicated_storage_credential": bool(str(opts.get("storage_username") or "").strip()),
        "can_read": can_read,
        "can_create": can_create,
        "can_write": can_write,
        "missing_permissions": missing,
        "grant_sql": grant_sql if not ready else None,
        "detail": detail or ("" if ready else "Missing required _udb_* internal storage permissions."),
    }


def format_metadata_location(source: DataSource, *, pg_schema: str = "udb_meta") -> str:
    """Human-readable label describing where metadata tables live."""
    family = resolve_engine_family(source.provider.value, source.extra_options)
    if _uses_sidecar_catalog(source):
        return f"~/.rad/catalogs/{source.id}.db (read-only sidecar)"
    if family == "sqlite":
        return f"{Path(source.database_name).name}:_udb_*"
    if family in ("postgres", "mssql"):
        return f"{source.database_name}.{pg_schema}._udb_*"
    return f"{source.database_name}._udb_*"


def _tokenize(text_val: str) -> set[str]:
    tokens = {t for t in _TOKEN_RE.findall(text_val.lower()) if len(t) >= 2 and t not in _STOP}
    stems = {t.rstrip("s") for t in tokens if len(t) >= 4}
    return tokens | stems


@dataclass
class SourceCatalogStore:
    """Repositories scoped directly to one source database's ``_udb_*`` tables."""

    source_id: str
    db: MetadataDatabase
    workspaces: SQLWorkspaceRepository
    sources: SQLDataSourceRepository
    runs: SQLScanRunRepository
    snapshots: SQLSnapshotRepository
    diffs: SQLDiffRepository
    jobs: SQLScanJobRepository
    ref_models: SQLReferenceModelRepository

    def get_fingerprint(self, workspace_id: str) -> SchemaFingerprintRow | None:
        with self.db.session() as sess:
            return sess.scalar(
                select(SchemaFingerprintRow).where(
                    SchemaFingerprintRow.workspace_id == workspace_id,
                    SchemaFingerprintRow.source_id == self.source_id,
                )
            )

    def save_fingerprint(
        self,
        workspace_id: str,
        snapshot_id: str,
        *,
        fingerprint_hash: str,
        object_count: int,
        column_count: int,
    ) -> None:
        with self.db.session() as sess:
            existing = sess.get(SchemaFingerprintRow, self.source_id)
            now = datetime.now(UTC)
            if existing is None:
                sess.add(
                    SchemaFingerprintRow(
                        source_id=self.source_id,
                        workspace_id=workspace_id,
                        snapshot_id=snapshot_id,
                        fingerprint_hash=fingerprint_hash,
                        object_count=object_count,
                        column_count=column_count,
                        checked_at=now,
                    )
                )
            else:
                existing.snapshot_id = snapshot_id
                existing.fingerprint_hash = fingerprint_hash
                existing.object_count = object_count
                existing.column_count = column_count
                existing.checked_at = now

    def rebuild_search_index(
        self,
        snapshot: CatalogSnapshot,
        approved_mappings: list[MappingCandidate] | None = None,
    ) -> int:
        """Populate ``_udb_search_index`` inside the source DB for minimal-token AI retrieval."""
        rows: list[SearchIndexRow] = []
        seen: set[tuple[str, str, str | None, str]] = set()

        def _add(
            token: str,
            obj_id: str,
            schema_name: str,
            obj_name: str,
            col_name: str | None,
            kind: str,
            weight: float,
        ) -> None:
            clean = token.strip().lower()[:120]
            if len(clean) < 2:
                return
            key = (clean, obj_id, col_name, kind)
            if key in seen:
                return
            seen.add(key)
            rows.append(
                SearchIndexRow(
                    id=new_id("sidx"),
                    snapshot_id=snapshot.id,
                    workspace_id=snapshot.workspace_id,
                    token=clean,
                    object_id=obj_id,
                    schema_name=schema_name,
                    object_name=obj_name,
                    column_name=col_name,
                    signal_kind=kind,
                    weight=weight,
                )
            )

        for obj in snapshot.objects:
            _add(obj.name, obj.id, obj.schema_name, obj.name, None, "table", 12.0)
            for tok in _tokenize(obj.name):
                _add(tok, obj.id, obj.schema_name, obj.name, None, "table", 8.0)
            # Index 2-char prefix combos (e.g. hr_employees -> hr, em, hrem)
            parts = [p for p in obj.name.lower().split("_") if p]
            if len(parts) >= 2:
                _add(parts[0][:2] + parts[1][:2], obj.id, obj.schema_name, obj.name, None, "prefix", 9.0)
            for col in obj.columns:
                _add(col.name, obj.id, obj.schema_name, obj.name, col.name, "column", 7.0)
                for tok in _tokenize(col.name):
                    _add(tok, obj.id, obj.schema_name, obj.name, col.name, "column", 4.0)

        obj_id_by_name = {(o.schema_name, o.name): o.id for o in snapshot.objects}
        for m in approved_mappings or []:
            if m.status != MappingStatus.APPROVED:
                continue
            oid = obj_id_by_name.get((m.schema_name, m.object_name))
            if not oid:
                continue
            for tok in _tokenize(f"{m.concept_id} {m.concept_name}"):
                _add(tok, oid, m.schema_name, m.object_name, m.column_name, "concept", 10.0)

        with self.db.session() as sess:
            sess.execute(
                delete(SearchIndexRow).where(SearchIndexRow.snapshot_id == snapshot.id)
            )
            sess.flush()
            if rows:
                sess.add_all(rows)
        return len(rows)

    def search_object_ids_for_tokens(
        self,
        workspace_id: str,
        snapshot_id: str,
        tokens: list[str],
        *,
        limit: int = 12,
    ) -> list[tuple[str, float]]:
        """Query ``_udb_search_index`` directly in SQL and return ranked ``(object_name, score)``."""
        if not tokens:
            return []
        from sqlalchemy import func

        with self.db.session() as sess:
            stmt = (
                select(
                    SearchIndexRow.object_name,
                    func.sum(SearchIndexRow.weight).label("score"),
                )
                .where(
                    SearchIndexRow.workspace_id == workspace_id,
                    SearchIndexRow.snapshot_id == snapshot_id,
                    SearchIndexRow.token.in_(tokens),
                )
                .group_by(SearchIndexRow.object_name)
                .order_by(
                    func.sum(SearchIndexRow.weight).desc(),
                    func.length(SearchIndexRow.object_name).asc(),
                    SearchIndexRow.object_name.asc(),
                )
                .limit(limit)
            )
            return [(str(r[0]), float(r[1])) for r in sess.execute(stmt).all()]

    def ensure_source_record(self, source: DataSource) -> DataSource:
        """Ensure workspace + source header row exist inside the source DB's ``_udb_*`` tables.

        If a connection with the same ``(workspace_id, name)`` already lives inside this
        database (e.g. re-attaching a database after removing its local pointer), reuse
        its original ``id`` and ``active_snapshot_id`` so existing snapshots, diffs,
        mappings, and chat history stay intact.
        """
        self.workspaces.create(Workspace(id=source.workspace_id, name=source.workspace_id))
        existing = self.sources.get(source.workspace_id, source.id)
        if existing is not None:
            return existing
        for candidate in self.sources.list_by_workspace(source.workspace_id):
            if candidate.name == source.name:
                reattached = candidate.model_copy(
                    update={
                        "provider": source.provider,
                        "host": source.host,
                        "port": source.port,
                        "database_name": source.database_name,
                        "username": source.username,
                        "secret_ref": source.secret_ref,
                        "include_schemas": source.include_schemas,
                        "exclude_schemas": source.exclude_schemas,
                        "schedule_interval_minutes": source.schedule_interval_minutes,
                    }
                )
                return self.sources.update(reattached)
        return self.sources.create(source)

    # ── In-DB Threaded Chat History (zero local files, isolated per DB) ───
    def create_chat_session(
        self, workspace_id: str, *, session_id: str | None = None, title: str = "New Chat"
    ) -> dict[str, Any]:
        sid = session_id or new_id("chat")
        clean_title = (title.strip()[:120] or "New Chat")
        now = datetime.now(UTC)
        with self.db.session() as sess:
            existing = sess.get(ChatSessionRow, sid)
            if existing is not None:
                if existing.workspace_id != workspace_id or existing.source_id != self.source_id:
                    raise CrossWorkspaceAccessError(
                        "Chat session belongs to another workspace or database.",
                        details={"session_id": sid},
                    )
                return {
                    "id": existing.id,
                    "source_id": existing.source_id,
                    "title": existing.title,
                    "turn_count": 0,
                    "created_at": existing.created_at.isoformat(),
                    "updated_at": existing.updated_at.isoformat(),
                }
            row = ChatSessionRow(
                id=sid,
                workspace_id=workspace_id,
                source_id=self.source_id,
                project_id="",
                user_id="_admin",
                external_session_id=sid,
                title=clean_title,
                created_at=now,
                updated_at=now,
            )
            sess.add(row)
        return {
            "id": sid,
            "source_id": self.source_id,
            "title": clean_title,
            "turn_count": 0,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }

    def list_chat_sessions(self, workspace_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.session() as sess:
            rows = list(
                sess.scalars(
                    select(ChatSessionRow)
                    .where(
                        ChatSessionRow.workspace_id == workspace_id,
                        ChatSessionRow.source_id == self.source_id,
                    )
                    .order_by(ChatSessionRow.updated_at.desc())
                    .limit(limit)
                ).all()
            )
            if not rows:
                return []
            sids = [r.id for r in rows]
            cnt_rows = sess.execute(
                select(ChatTurnRow.session_id, func.count(ChatTurnRow.id))
                .where(ChatTurnRow.session_id.in_(sids))
                .group_by(ChatTurnRow.session_id)
            ).all()
            counts = {str(sid): int(cnt) for sid, cnt in cnt_rows}
            return [
                {
                    "id": r.id,
                    "source_id": r.source_id,
                    "title": r.title,
                    "turn_count": counts.get(r.id, 0),
                    "created_at": r.created_at.isoformat(),
                    "updated_at": r.updated_at.isoformat(),
                }
                for r in rows
            ]

    def get_chat_session_turns(self, workspace_id: str, session_id: str) -> list[dict[str, Any]]:
        with self.db.session() as sess:
            rows = list(
                sess.scalars(
                    select(ChatTurnRow)
                    .where(
                        ChatTurnRow.workspace_id == workspace_id,
                        ChatTurnRow.source_id == self.source_id,
                        ChatTurnRow.session_id == session_id,
                    )
                    .order_by(ChatTurnRow.created_at.asc())
                ).all()
            )
            return [
                {
                    "id": r.id,
                    "session_id": r.session_id,
                    "question": r.question,
                    "normalized_question": r.normalized_question,
                    "intent": r.intent,
                    "sql": r.sql,
                    "referenced_tables": list(r.referenced_tables_json or []),
                    "response_summary": r.response_summary,
                    "structured_output": dict(r.structured_json or {}),
                    "summary_source": r.summary_source,
                    "provider_used": r.provider_used,
                    "model_used": r.model_used,
                    "snapshot_id": r.snapshot_id,
                    "input_tokens": r.input_tokens,
                    "output_tokens": r.output_tokens,
                    "tokens_per_sec": r.tokens_per_sec,
                    "duration_ms": r.duration_ms,
                    "tokens_saved_pct": r.tokens_saved_pct,
                    "reasoning_steps": list(r.reasoning_steps_json or []),
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ]

    def save_chat_turn(
        self,
        workspace_id: str,
        session_id: str,
        *,
        question: str,
        normalized_question: str = "",
        intent: str = "data_query",
        sql: str = "",
        referenced_tables: list[str] | tuple[str, ...] = (),
        response_summary: str = "",
        structured_output: dict[str, Any] | None = None,
        summary_source: str = "code",
        provider_used: str = "builtin",
        model_used: str = "",
        snapshot_id: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        tokens_per_sec: float = 0.0,
        duration_ms: float = 0.0,
        tokens_saved_pct: float = 0.0,
        reasoning_steps: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        auto_title = (normalized_question or question).strip().replace("\n", " ")[:72] or "New Chat"
        with self.db.session() as sess:
            sess_row = sess.get(ChatSessionRow, session_id)
            if sess_row is not None and (
                sess_row.workspace_id != workspace_id or sess_row.source_id != self.source_id
            ):
                raise CrossWorkspaceAccessError(
                    "Chat session belongs to another workspace or database.",
                    details={"session_id": session_id},
                )
            if sess_row is None:
                sess_row = ChatSessionRow(
                    id=session_id,
                    workspace_id=workspace_id,
                    source_id=self.source_id,
                    project_id="",
                    user_id="_admin",
                    external_session_id=session_id,
                    title=auto_title,
                    created_at=now,
                    updated_at=now,
                )
                sess.add(sess_row)
                sess.flush()
            else:
                if sess_row.title == "New Chat":
                    sess_row.title = auto_title
                sess_row.updated_at = now
            title_out = sess_row.title

            next_seq = (
                int(
                    sess.scalar(
                        select(func.max(ChatTurnRow.seq)).where(ChatTurnRow.session_id == session_id)
                    )
                    or 0
                )
                + 1
            )
            turn_row = ChatTurnRow(
                id=new_id("turn"),
                session_id=session_id,
                workspace_id=workspace_id,
                source_id=self.source_id,
                project_id=sess_row.project_id,
                user_id=sess_row.user_id,
                external_session_id=sess_row.external_session_id or session_id,
                seq=next_seq,
                question=question,
                normalized_question=normalized_question or question,
                intent=intent,
                sql=sql,
                referenced_tables_json=list(referenced_tables),
                response_summary=response_summary,
                structured_json=dict(structured_output or {}),
                summary_source=summary_source,
                provider_used=provider_used,
                model_used=model_used,
                snapshot_id=snapshot_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                tokens_per_sec=tokens_per_sec,
                duration_ms=duration_ms,
                tokens_saved_pct=tokens_saved_pct,
                reasoning_steps_json=list(reasoning_steps),
                created_at=now,
            )
            sess.add(turn_row)
            return {"session_id": session_id, "session_title": title_out, "turn_id": turn_row.id}

    def rename_chat_session(self, workspace_id: str, session_id: str, title: str) -> bool:
        clean = title.strip()[:120]
        if not clean:
            return False
        with self.db.session() as sess:
            row = sess.scalar(
                select(ChatSessionRow).where(
                    ChatSessionRow.id == session_id,
                    ChatSessionRow.workspace_id == workspace_id,
                    ChatSessionRow.source_id == self.source_id,
                )
            )
            if row is None:
                return False
            row.title = clean
            row.updated_at = datetime.now(UTC)
            return True

    def delete_chat_session(self, workspace_id: str, session_id: str) -> bool:
        with self.db.session() as sess:
            row = sess.scalar(
                select(ChatSessionRow).where(
                    ChatSessionRow.id == session_id,
                    ChatSessionRow.workspace_id == workspace_id,
                    ChatSessionRow.source_id == self.source_id,
                )
            )
            if row is None:
                return False
            sess.execute(delete(ChatTurnRow).where(ChatTurnRow.session_id == session_id))
            sess.delete(row)
            return True

    def clear_all_chat_sessions(self, workspace_id: str) -> int:
        with self.db.session() as sess:
            sids = list(
                sess.scalars(
                    select(ChatSessionRow.id).where(
                        ChatSessionRow.workspace_id == workspace_id,
                        ChatSessionRow.source_id == self.source_id,
                    )
                ).all()
            )
            if not sids:
                return 0
            sess.execute(delete(ChatTurnRow).where(ChatTurnRow.session_id.in_(sids)))
            sess.execute(delete(ChatSessionRow).where(ChatSessionRow.id.in_(sids)))
            return len(sids)

    # ── Unified Project/User/Session Memory (stored in THIS source DB's _udb_* tables) ──

    def _session_dict(self, r: ChatSessionRow, *, rolling_summary: str = "") -> dict[str, Any]:
        ext_sid = r.external_session_id or r.id
        return {
            "id": r.id,
            "session_id": ext_sid,
            "external_session_id": ext_sid,
            "internal_session_id": r.id,
            "workspace_id": r.workspace_id,
            "source_id": r.source_id,
            "project_id": r.project_id,
            "external_user_id": r.user_id,
            "snapshot_id": None,
            "title": (r.title or "New conversation").strip() or "New conversation",
            "status": r.status or "active",
            "rolling_summary": rolling_summary,
            "message_count": int(r.message_count or 0),
            "last_message": r.last_message_preview or "",
            "last_message_at": r.last_message_at.isoformat() if r.last_message_at else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }

    def get_or_create_scoped_session(
        self,
        workspace_id: str,
        *,
        project_id: str,
        user_id: str,
        external_session_id: str,
        title: str | None = None,
        api_key_id: str | None = None,
        expires_at: datetime | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> dict[str, Any]:
        ext_user = (user_id or "_shared").strip()[:128] or "_shared"
        ext_sid = (external_session_id or "").strip()[:128] or new_id("ses")
        clean_title = (title or "").strip()[:200]
        now = datetime.now(UTC)
        try:
            with self.db.session() as sess:
                row = sess.scalar(
                    select(ChatSessionRow).where(
                        ChatSessionRow.workspace_id == workspace_id,
                        ChatSessionRow.source_id == self.source_id,
                        ChatSessionRow.project_id == project_id,
                        ChatSessionRow.user_id == ext_user,
                        ChatSessionRow.external_session_id == ext_sid,
                    )
                )
                if row is None:
                    c_at = created_at or now
                    u_at = updated_at or c_at
                    row = ChatSessionRow(
                        id=new_id("cses"),
                        workspace_id=workspace_id,
                        source_id=self.source_id,
                        project_id=project_id,
                        user_id=ext_user,
                        external_session_id=ext_sid,
                        api_key_id=api_key_id,
                        title=clean_title or "New conversation",
                        status="active",
                        message_count=0,
                        last_message_preview="",
                        expires_at=expires_at,
                        created_at=c_at,
                        updated_at=u_at,
                    )
                    sess.add(row)
                    sess.flush()
                else:
                    if clean_title and (not row.title or row.title in ("New conversation", "New Chat")):
                        row.title = clean_title
                    if expires_at is not None:
                        row.expires_at = expires_at
                    sess.flush()
                sum_row = sess.scalar(
                    select(MemorySummaryRow)
                    .where(MemorySummaryRow.session_id == row.id)
                    .order_by(MemorySummaryRow.updated_at.desc())
                    .limit(1)
                )
                return self._session_dict(row, rolling_summary=sum_row.summary if sum_row else "")
        except IntegrityError:
            # Concurrent creation raced against uq_udb_cs_scope -> re-read winning row cleanly
            existing = self.find_scoped_session(
                workspace_id,
                project_id=project_id,
                user_id=ext_user,
                external_session_id=ext_sid,
            )
            if existing is not None:
                return existing
            raise

    def find_scoped_session(
        self,
        workspace_id: str,
        *,
        project_id: str,
        user_id: str,
        external_session_id: str,
    ) -> dict[str, Any] | None:
        ext_user = (user_id or "_shared").strip()[:128] or "_shared"
        with self.db.session() as sess:
            row = sess.scalar(
                select(ChatSessionRow).where(
                    ChatSessionRow.workspace_id == workspace_id,
                    ChatSessionRow.source_id == self.source_id,
                    ChatSessionRow.project_id == project_id,
                    ChatSessionRow.user_id == ext_user,
                    ChatSessionRow.external_session_id == external_session_id,
                )
            )
            if row is None:
                return None
            sum_row = sess.scalar(
                select(MemorySummaryRow)
                .where(MemorySummaryRow.session_id == row.id)
                .order_by(MemorySummaryRow.updated_at.desc())
                .limit(1)
            )
            return self._session_dict(row, rolling_summary=sum_row.summary if sum_row else "")

    def list_scoped_sessions(
        self,
        workspace_id: str,
        *,
        project_id: str,
        user_id: str,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        ext_user = (user_id or "_shared").strip()[:128] or "_shared"
        capped = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        with self.db.session() as sess:
            flt = (
                ChatSessionRow.workspace_id == workspace_id,
                ChatSessionRow.source_id == self.source_id,
                ChatSessionRow.project_id == project_id,
                ChatSessionRow.user_id == ext_user,
            )
            total = int(sess.scalar(select(func.count()).select_from(ChatSessionRow).where(*flt)) or 0)
            rows = list(
                sess.scalars(
                    select(ChatSessionRow)
                    .where(*flt)
                    .order_by(ChatSessionRow.updated_at.desc(), ChatSessionRow.id.desc())
                    .offset(off)
                    .limit(capped)
                )
            )
            return [self._session_dict(r) for r in rows], total

    def list_all_project_sessions(
        self,
        workspace_id: str,
        *,
        project_id: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 200))
        with self.db.session() as sess:
            rows = list(
                sess.scalars(
                    select(ChatSessionRow)
                    .where(
                        ChatSessionRow.workspace_id == workspace_id,
                        ChatSessionRow.source_id == self.source_id,
                        ChatSessionRow.project_id == project_id,
                    )
                    .order_by(ChatSessionRow.updated_at.desc(), ChatSessionRow.id.desc())
                    .limit(capped)
                )
            )
            return [self._session_dict(r) for r in rows]

    def _turn_rows_to_messages(self, turns: list[ChatTurnRow]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for t in turns:
            ts = t.created_at.isoformat() if t.created_at else None
            if t.question:
                out.append(
                    {
                        "id": f"{t.id}_u",
                        "role": "user",
                        "content": t.question,
                        "created_at": ts,
                        "snapshot_id": t.snapshot_id or None,
                    }
                )
            a_text = (t.assistant_content or t.response_summary or "").strip()
            if a_text:
                out.append(
                    {
                        "id": t.id,
                        "role": "assistant",
                        "content": a_text,
                        "summary": t.response_summary or None,
                        "sql": t.sql or None,
                        "referenced_tables": list(t.referenced_tables_json or []),
                        "table_meta": t.table_meta_json,
                        "structured_output": dict(t.structured_json or {}) or None,
                        "trace": t.trace_json,
                        "snapshot_id": t.snapshot_id or None,
                        "created_at": ts,
                    }
                )
        return out

    def get_scoped_messages(
        self,
        workspace_id: str,
        *,
        project_id: str,
        user_id: str,
        external_session_id: str,
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], int]:
        ext_user = (user_id or "_shared").strip()[:128] or "_shared"
        with self.db.session() as sess:
            srow = sess.scalar(
                select(ChatSessionRow).where(
                    ChatSessionRow.workspace_id == workspace_id,
                    ChatSessionRow.source_id == self.source_id,
                    ChatSessionRow.project_id == project_id,
                    ChatSessionRow.user_id == ext_user,
                    ChatSessionRow.external_session_id == external_session_id,
                )
            )
            if srow is None:
                return None, [], 0
            turns = list(
                sess.scalars(
                    select(ChatTurnRow)
                    .where(ChatTurnRow.session_id == srow.id)
                    .order_by(ChatTurnRow.seq, ChatTurnRow.created_at, ChatTurnRow.id)
                )
            )
            msgs = self._turn_rows_to_messages(turns)
            total = len(msgs)
            sliced = msgs[max(0, int(offset)) : max(0, int(offset)) + max(1, min(int(limit), 500))]
            return self._session_dict(srow), sliced, total

    def get_scoped_recent_messages(self, internal_session_id: str, *, limit: int = 24) -> list[dict[str, Any]]:
        with self.db.session() as sess:
            turns = list(
                sess.scalars(
                    select(ChatTurnRow)
                    .where(ChatTurnRow.session_id == internal_session_id)
                    .order_by(ChatTurnRow.seq.desc(), ChatTurnRow.created_at.desc())
                    .limit(max(1, min(int(limit), 100)))
                )
            )
            turns.reverse()
            return self._turn_rows_to_messages(turns)

    def find_scoped_by_idempotency_key(
        self, internal_session_id: str, idempotency_key: str
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        clean_k = (idempotency_key or "").strip()[:120]
        if not clean_k:
            return None
        with self.db.session() as sess:
            t = sess.scalar(
                select(ChatTurnRow).where(
                    ChatTurnRow.session_id == internal_session_id,
                    ChatTurnRow.idempotency_key == clean_k,
                )
            )
            if t is None:
                return None
            msgs = self._turn_rows_to_messages([t])
            if len(msgs) == 2:
                return msgs[0], msgs[1]
            return None

    def save_scoped_exchange(
        self,
        internal_session_id: str,
        *,
        user_content: str,
        assistant_content: str,
        idempotency_key: str | None = None,
        sql_text: str | None = None,
        referenced_tables: list[str] | None = None,
        summary_text: str | None = None,
        table_meta: dict[str, Any] | None = None,
        structured_output: dict[str, Any] | None = None,
        trace: dict[str, Any] | None = None,
        snapshot_id: str = "",
        provider_used: str = "builtin",
        model_used: str = "",
        duration_ms: float = 0.0,
        last_intent: str = "",
        last_normalized_question: str = "",
        prior_legacy_messages: list[dict[str, str]] | None = None,
        rolling_window: int = 6,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Persist one exchange into ``_udb_chat_turns``, ``_udb_memory_summaries``, and ``_udb_memory_context``."""
        clean_idemp = (idempotency_key or "").strip()[:120] or None
        now = datetime.now(UTC)
        try:
            with self.db.session() as sess:
                return self._save_scoped_exchange_in_tx(
                    sess,
                    internal_session_id=internal_session_id,
                    user_content=user_content,
                    assistant_content=assistant_content,
                    clean_idemp=clean_idemp,
                    sql_text=sql_text,
                    referenced_tables=referenced_tables,
                    summary_text=summary_text,
                    table_meta=table_meta,
                    structured_output=structured_output,
                    trace=trace,
                    snapshot_id=snapshot_id,
                    provider_used=provider_used,
                    model_used=model_used,
                    duration_ms=duration_ms,
                    last_intent=last_intent,
                    last_normalized_question=last_normalized_question,
                    prior_legacy_messages=prior_legacy_messages,
                    rolling_window=rolling_window,
                    now=now,
                )
        except IntegrityError:
            if clean_idemp:
                existing_pair = self.find_scoped_by_idempotency_key(internal_session_id, clean_idemp)
                if existing_pair is not None:
                    return existing_pair
            raise

    def _save_scoped_exchange_in_tx(
        self,
        sess: Any,
        *,
        internal_session_id: str,
        user_content: str,
        assistant_content: str,
        clean_idemp: str | None,
        sql_text: str | None,
        referenced_tables: list[str] | None,
        summary_text: str | None,
        table_meta: dict[str, Any] | None,
        structured_output: dict[str, Any] | None,
        trace: dict[str, Any] | None,
        snapshot_id: str,
        provider_used: str,
        model_used: str,
        duration_ms: float,
        last_intent: str,
        last_normalized_question: str,
        prior_legacy_messages: list[dict[str, str]] | None,
        rolling_window: int,
        now: datetime,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if True:
            srow = sess.get(ChatSessionRow, internal_session_id)
            if srow is None:
                raise NotFoundError("Session not found in connected source database.")
            if clean_idemp:
                existing = sess.scalar(
                    select(ChatTurnRow).where(
                        ChatTurnRow.session_id == internal_session_id,
                        ChatTurnRow.idempotency_key == clean_idemp,
                    )
                )
                if existing is not None:
                    pair = self._turn_rows_to_messages([existing])
                    return pair[0], pair[1]

            cur_seq = int(
                sess.scalar(
                    select(func.max(ChatTurnRow.seq)).where(ChatTurnRow.session_id == internal_session_id)
                )
                or 0
            )
            # Legacy compatibility: only seed caller-supplied history when session is brand-new/empty
            if cur_seq == 0 and prior_legacy_messages:
                idx_p = 0
                while idx_p < len(prior_legacy_messages):
                    pm = prior_legacy_messages[idx_p]
                    role_p = str(pm.get("role") or "").lower()
                    body_p = str(pm.get("content") or "").strip()
                    if not body_p or role_p not in ("user", "assistant"):
                        idx_p += 1
                        continue
                    q_p = body_p if role_p == "user" else ""
                    a_p = body_p if role_p == "assistant" else ""
                    if (
                        role_p == "user"
                        and idx_p + 1 < len(prior_legacy_messages)
                        and str(prior_legacy_messages[idx_p + 1].get("role") or "").lower() == "assistant"
                    ):
                        a_p = str(prior_legacy_messages[idx_p + 1].get("content") or "").strip()
                        idx_p += 2
                    else:
                        idx_p += 1
                    cur_seq += 1
                    sess.add(
                        ChatTurnRow(
                            id=new_id("turn"),
                            session_id=srow.id,
                            workspace_id=srow.workspace_id,
                            source_id=self.source_id,
                            project_id=srow.project_id,
                            user_id=srow.user_id,
                            external_session_id=srow.external_session_id,
                            seq=cur_seq,
                            question=q_p,
                            normalized_question=q_p,
                            response_summary=a_p,
                            assistant_content=a_p,
                            created_at=now,
                        )
                    )
            next_seq = cur_seq + 1
            turn_row = ChatTurnRow(
                id=new_id("turn"),
                session_id=srow.id,
                workspace_id=srow.workspace_id,
                source_id=self.source_id,
                project_id=srow.project_id,
                user_id=srow.user_id,
                external_session_id=srow.external_session_id,
                seq=next_seq,
                idempotency_key=clean_idemp,
                question=user_content,
                normalized_question=user_content,
                sql=sql_text or "",
                referenced_tables_json=list(referenced_tables or []),
                response_summary=summary_text or assistant_content[:2000],
                assistant_content=assistant_content,
                structured_json=dict(structured_output or {}),
                table_meta_json=table_meta,
                trace_json=trace,
                provider_used=provider_used,
                model_used=model_used,
                snapshot_id=snapshot_id or "",
                duration_ms=float(duration_ms or 0.0),
                created_at=now,
            )
            sess.add(turn_row)
            srow.message_count = next_seq * 2
            srow.last_message_preview = assistant_content.replace("\n", " ").strip()[:500]
            srow.last_message_at = now
            srow.updated_at = now
            if not srow.title or srow.title in ("New conversation", "New Chat"):
                srow.title = " ".join(user_content.replace("\n", " ").split())[:60] or "New conversation"

            # Maintain rolling summary inside _udb_memory_summaries for long conversations
            if next_seq > rolling_window:
                older = list(
                    sess.scalars(
                        select(ChatTurnRow)
                        .where(ChatTurnRow.session_id == srow.id, ChatTurnRow.seq <= next_seq - rolling_window)
                        .order_by(ChatTurnRow.seq)
                    )
                )
                bullets = [
                    f"U: {' '.join(ot.question.split())[:80]} | A: {' '.join((ot.response_summary or ot.assistant_content).split())[:80]}"
                    for ot in older[-10:]
                ]
                sum_text = " ; ".join(bullets)[:1500]
                existing_sum = sess.scalar(
                    select(MemorySummaryRow).where(MemorySummaryRow.session_id == srow.id).limit(1)
                )
                if existing_sum is None:
                    sess.add(
                        MemorySummaryRow(
                            id=new_id("msum"),
                            session_id=srow.id,
                            workspace_id=srow.workspace_id,
                            source_id=self.source_id,
                            project_id=srow.project_id,
                            user_id=srow.user_id,
                            summary=sum_text,
                            covered_from_seq=1,
                            covered_to_seq=next_seq - rolling_window,
                            updated_at=now,
                        )
                    )
                else:
                    existing_sum.summary = sum_text
                    existing_sum.covered_to_seq = next_seq - rolling_window
                    existing_sum.updated_at = now

            # Persist context snapshot inside _udb_memory_context
            ctx_payload = {
                "last_tables": list(referenced_tables or [])[:10],
                "last_snapshot_id": snapshot_id or "",
                "last_seq": next_seq,
                "last_intent": (last_intent or "")[:64],
                "last_normalized_question": (last_normalized_question or user_content)[:300],
                "last_sql_summary": (sql_text or "")[:300],
            }
            existing_ctx = sess.scalar(
                select(MemoryContextRow).where(
                    MemoryContextRow.session_id == srow.id,
                    MemoryContextRow.context_key == "session_state",
                )
            )
            if existing_ctx is None:
                sess.add(
                    MemoryContextRow(
                        id=new_id("mctx"),
                        session_id=srow.id,
                        workspace_id=srow.workspace_id,
                        source_id=self.source_id,
                        project_id=srow.project_id,
                        user_id=srow.user_id,
                        context_key="session_state",
                        context_value_json=ctx_payload,
                        snapshot_id=snapshot_id or "",
                        updated_at=now,
                    )
                )
            else:
                existing_ctx.context_value_json = ctx_payload
                existing_ctx.snapshot_id = snapshot_id or ""
                existing_ctx.updated_at = now

            sess.flush()
            pair = self._turn_rows_to_messages([turn_row])
            return pair[0], pair[1]

    def rename_scoped_session(
        self,
        workspace_id: str,
        *,
        project_id: str,
        user_id: str,
        external_session_id: str,
        title: str,
    ) -> dict[str, Any] | None:
        ext_user = (user_id or "_shared").strip()[:128] or "_shared"
        clean_title = (title or "").strip()[:200]
        if not clean_title:
            raise ValidationError("Session title must not be empty.")
        with self.db.session() as sess:
            row = sess.scalar(
                select(ChatSessionRow).where(
                    ChatSessionRow.workspace_id == workspace_id,
                    ChatSessionRow.source_id == self.source_id,
                    ChatSessionRow.project_id == project_id,
                    ChatSessionRow.user_id == ext_user,
                    ChatSessionRow.external_session_id == external_session_id,
                )
            )
            if row is None:
                return None
            row.title = clean_title
            row.updated_at = datetime.now(UTC)
            sess.flush()
            return self._session_dict(row)

    def delete_scoped_session(
        self,
        workspace_id: str,
        *,
        project_id: str,
        user_id: str,
        external_session_id: str,
    ) -> str | None:
        ext_user = (user_id or "_shared").strip()[:128] or "_shared"
        with self.db.session() as sess:
            row = sess.scalar(
                select(ChatSessionRow).where(
                    ChatSessionRow.workspace_id == workspace_id,
                    ChatSessionRow.source_id == self.source_id,
                    ChatSessionRow.project_id == project_id,
                    ChatSessionRow.user_id == ext_user,
                    ChatSessionRow.external_session_id == external_session_id,
                )
            )
            if row is None:
                return None
            internal_id = row.id
            sess.execute(delete(MemorySummaryRow).where(MemorySummaryRow.session_id == internal_id))
            sess.execute(delete(MemoryContextRow).where(MemoryContextRow.session_id == internal_id))
            sess.execute(delete(ChatTurnRow).where(ChatTurnRow.session_id == internal_id))
            sess.delete(row)
            return internal_id

    def prune_expired_sessions(
        self,
        workspace_id: str,
        *,
        project_id: str | None = None,
        retention_days: int = 0,
    ) -> int:
        """Delete sessions past ``expires_at`` or older than ``retention_days`` (0 = age pruning off)."""
        now = datetime.now(UTC)
        conds = [
            ChatSessionRow.workspace_id == workspace_id,
            ChatSessionRow.source_id == self.source_id,
        ]
        if project_id is not None:
            conds.append(ChatSessionRow.project_id == project_id)
        expiry_conds: list[Any] = [
            ChatSessionRow.expires_at.is_not(None) & (ChatSessionRow.expires_at <= now)
        ]
        if int(retention_days or 0) > 0:
            cutoff = now - timedelta(days=int(retention_days))
            expiry_conds.append(ChatSessionRow.updated_at < cutoff)
        with self.db.session() as sess:
            sids = list(
                sess.scalars(
                    select(ChatSessionRow.id).where(*conds, or_(*expiry_conds))
                ).all()
            )
            if not sids:
                return 0
            sess.execute(delete(MemorySummaryRow).where(MemorySummaryRow.session_id.in_(sids)))
            sess.execute(delete(MemoryContextRow).where(MemoryContextRow.session_id.in_(sids)))
            sess.execute(delete(ChatTurnRow).where(ChatTurnRow.session_id.in_(sids)))
            sess.execute(delete(ChatSessionRow).where(ChatSessionRow.id.in_(sids)))
            return len(sids)

    def import_scoped_messages_idempotent(
        self,
        internal_session_id: str,
        messages: list[dict[str, Any]],
    ) -> tuple[int, int]:
        """Import paired user/assistant messages idempotently into ``_udb_chat_turns``."""
        imported = 0
        skipped = 0
        with self.db.session() as sess:
            srow = sess.get(ChatSessionRow, internal_session_id)
            if srow is None:
                raise NotFoundError("Session not found.")
            cur_seq = int(
                sess.scalar(
                    select(func.max(ChatTurnRow.seq)).where(ChatTurnRow.session_id == internal_session_id)
                )
                or 0
            )
            # Pair consecutive (user, assistant) entries into turns
            idx = 0
            last_text = srow.last_message_preview or ""
            last_dt = srow.updated_at or datetime.now(UTC)
            while idx < len(messages):
                m = messages[idx]
                role = str(m.get("role") or "").lower()
                content = str(m.get("content") or "").strip()
                ext_id = str(m.get("external_id") or m.get("id") or f"{idx}").strip()[:100]
                if not content or role not in ("user", "assistant"):
                    skipped += 1
                    idx += 1
                    continue
                q_text = content if role == "user" else ""
                a_text = content if role == "assistant" else ""
                if role == "user" and idx + 1 < len(messages) and str(messages[idx + 1].get("role") or "").lower() == "assistant":
                    a_text = str(messages[idx + 1].get("content") or "").strip()
                    idx += 2
                    pair_count = 2
                else:
                    idx += 1
                    pair_count = 1
                idemp = f"mig:{ext_id}"
                exists = sess.scalar(
                    select(ChatTurnRow.id).where(
                        ChatTurnRow.session_id == internal_session_id,
                        ChatTurnRow.idempotency_key == idemp,
                    )
                )
                if exists is not None:
                    skipped += pair_count
                    continue
                raw_ts = m.get("created_at")
                msg_dt = datetime.now(UTC)
                if isinstance(raw_ts, str) and raw_ts.strip():
                    try:
                        parsed = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                        msg_dt = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
                    except ValueError:
                        msg_dt = datetime.now(UTC)
                cur_seq += 1
                sess.add(
                    ChatTurnRow(
                        id=new_id("turn"),
                        session_id=srow.id,
                        workspace_id=srow.workspace_id,
                        source_id=self.source_id,
                        project_id=srow.project_id,
                        user_id=srow.user_id,
                        external_session_id=srow.external_session_id,
                        seq=cur_seq,
                        idempotency_key=idemp,
                        question=q_text,
                        normalized_question=q_text,
                        response_summary=a_text,
                        assistant_content=a_text,
                        created_at=msg_dt,
                    )
                )
                imported += pair_count
                last_text = (a_text or q_text).replace("\n", " ").strip()[:500]
                last_dt = msg_dt
            if imported > 0:
                srow.message_count = int(srow.message_count or 0) + imported
                srow.last_message_preview = last_text
                srow.last_message_at = last_dt
                srow.updated_at = last_dt
                sess.flush()
        return imported, skipped


class InDBCatalogManager:
    """Manages cached per-source ``SourceCatalogStore`` connections into connected DBs."""

    def __init__(
        self,
        resolver: SecretResolver,
        *,
        pg_schema: str = "udb_meta",
        allow_sidecar_catalog: bool = False,
    ) -> None:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", pg_schema):
            raise ValueError(f"Invalid metadata schema identifier: {pg_schema!r}")
        self._resolver = resolver
        self._pg_schema = pg_schema
        self._allow_sidecar_catalog = allow_sidecar_catalog
        self._stores: dict[str, tuple[tuple[str, str | None, int | None, str, str | None, str, str, str], SourceCatalogStore]] = {}
        self._lock = threading.Lock()

    def _signature(self, source: DataSource) -> tuple[str, str | None, int | None, str, str | None, str, str, str]:
        opts = source.extra_options or {}
        return (
            source.provider.value,
            source.host,
            source.port,
            source.database_name,
            source.username,
            source.secret_ref.uri,
            str(opts.get("storage_username") or ""),
            str(opts.get("storage_secret_ref") or ""),
        )

    def _ensure_dedicated_schema(self, engine: Engine) -> None:
        if engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{self._pg_schema}"'))  # nosec B608 - validated identifier
        elif engine.dialect.name == "mssql":
            with engine.begin() as conn:
                exists = conn.execute(
                    text("SELECT 1 FROM sys.schemas WHERE name = :schema_name"),
                    {"schema_name": self._pg_schema},
                ).first()
                if exists is None:
                    conn.execute(text(f"CREATE SCHEMA [{self._pg_schema}]"))  # nosec B608 - validated identifier

    def get_store(self, source: DataSource) -> SourceCatalogStore:
        with self._lock:
            sig = self._signature(source)
            cached = self._stores.get(source.id)
            if cached is not None:
                cached_sig, cached_store = cached
                if cached_sig == sig:
                    return cached_store
                # Connection details changed -> dispose stale engine before reconnecting
                cached_store.db.dispose()
                self._stores.pop(source.id, None)
            db_url = build_in_db_url(
                source,
                self._resolver,
                pg_schema=self._pg_schema,
                allow_sidecar_catalog=self._allow_sidecar_catalog,
            )
            meta_db = MetadataDatabase(db_url)
            try:
                self._ensure_dedicated_schema(meta_db.engine)
                meta_db.create_schema()
            except ValidationError:
                raise
            except Exception as exc:
                meta_db.dispose()
                family = resolve_engine_family(source.provider.value, source.extra_options)
                opts = source.extra_options or {}
                storage_user = str(opts.get("storage_username") or source.username or "").strip()
                grant_hint = _grant_template_for_family(
                    family, source.database_name, storage_user, self._pg_schema
                )
                raise ValidationError(
                    f"Cannot initialize internal _udb_* metadata & memory tables in '{source.database_name}'. "
                    f"No fallback database was used. Missing permissions or DDL error: {str(exc)[:260]} "
                    f"Grant template: {grant_hint}",
                    details={"source_id": source.id, "location": format_metadata_location(source, pg_schema=self._pg_schema)},
                ) from exc
            store = SourceCatalogStore(
                source_id=source.id,
                db=meta_db,
                workspaces=SQLWorkspaceRepository(meta_db),
                sources=SQLDataSourceRepository(meta_db),
                runs=SQLScanRunRepository(meta_db),
                snapshots=SQLSnapshotRepository(meta_db),
                diffs=SQLDiffRepository(meta_db),
                jobs=SQLScanJobRepository(meta_db),
                ref_models=SQLReferenceModelRepository(meta_db),
            )
            canonical = store.ensure_source_record(source)
            store.source_id = canonical.id
            self._stores[canonical.id] = (sig, store)
            return store

    def dispose_source(self, source_id: str) -> None:
        with self._lock:
            entry = self._stores.pop(source_id, None)
            if entry is not None:
                entry[1].db.dispose()

    def dispose_all(self) -> None:
        with self._lock:
            for _sig, store in self._stores.values():
                store.db.dispose()
            self._stores.clear()
