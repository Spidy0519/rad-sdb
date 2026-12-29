"""Co-located in-database metadata catalog manager, drift tracker, and SQL search index."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, delete, func, select, text
from sqlalchemy.engine import URL

from rad_sdb.core.errors import CrossWorkspaceAccessError
from rad_sdb.core.ids import new_id
from rad_sdb.core.paths import ensure_rad_home
from rad_sdb.core.secrets import SecretResolver
from rad_sdb.metadata.models import CatalogSnapshot, DataSource, ProviderType, Workspace
from rad_sdb.reference_model.models import MappingCandidate, MappingStatus

from .database import MetadataDatabase
from .models import ChatSessionRow, ChatTurnRow, SchemaFingerprintRow, SearchIndexRow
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


def build_in_db_url(source: DataSource, resolver: SecretResolver, *, pg_schema: str = "udb_meta") -> str | URL:
    """Build a write-capable URL targeting the source DB for ``_udb_*`` metadata tables ONLY."""
    if source.provider == ProviderType.SQLITE:
        path = Path(source.database_name).expanduser().resolve()
        return f"sqlite:///{path.as_posix()}"
    password = resolver.resolve(source.secret_ref)
    if source.provider == ProviderType.MYSQL:
        return URL.create(
            drivername="mysql+pymysql",
            username=source.username,
            password=password,
            host=source.host or "127.0.0.1",
            port=source.port or 3306,
            database=source.database_name,
        )
    if source.provider == ProviderType.POSTGRES:
        return URL.create(
            drivername="postgresql+psycopg",
            username=source.username,
            password=password,
            host=source.host or "127.0.0.1",
            port=source.port or 5432,
            database=source.database_name,
            query={"options": f"-csearch_path={pg_schema},public"},
        )
    if source.provider == ProviderType.MSSQL:
        driver = str(source.extra_options.get("odbc_driver") or "ODBC Driver 17 for SQL Server")
        trust_cert = "yes" if source.extra_options.get("trust_server_certificate") is True else "no"
        return URL.create(
            drivername="mssql+pyodbc",
            username=source.username,
            password=password,
            host=source.host or "127.0.0.1",
            port=source.port or 1433,
            database=source.database_name,
            query={"driver": driver, "TrustServerCertificate": trust_cert},
        )
    if source.provider in (ProviderType.SNOWFLAKE, ProviderType.DATABRICKS):
        # Cloud warehouses stay strictly read-only; store their catalog in ~/.rad/catalogs/<source_id>.db
        rad_dir = ensure_rad_home() / "catalogs"
        rad_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", source.id)
        return f"sqlite:///{(rad_dir / f'{safe_id}.db').as_posix()}"
    raise ValueError(f"Unsupported provider: {source.provider}")


def format_metadata_location(source: DataSource, *, pg_schema: str = "udb_meta") -> str:
    """Human-readable label describing where metadata tables live inside the source DB."""
    if source.provider == ProviderType.SQLITE:
        return f"{Path(source.database_name).name}:_udb_*"
    if source.provider in (ProviderType.SNOWFLAKE, ProviderType.DATABRICKS):
        return f"~/.rad/catalogs/{source.id}.db (read-only warehouse)"
    if source.provider in (ProviderType.POSTGRES, ProviderType.MSSQL):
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

            turn_row = ChatTurnRow(
                id=new_id("turn"),
                session_id=session_id,
                workspace_id=workspace_id,
                source_id=self.source_id,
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


class InDBCatalogManager:
    """Manages cached per-source ``SourceCatalogStore`` connections into connected DBs."""

    def __init__(self, resolver: SecretResolver, *, pg_schema: str = "udb_meta") -> None:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", pg_schema):
            raise ValueError(f"Invalid metadata schema identifier: {pg_schema!r}")
        self._resolver = resolver
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", pg_schema):
            raise ValueError(f"Invalid metadata schema identifier: {pg_schema!r}")
        self._pg_schema = pg_schema
        self._stores: dict[str, tuple[tuple[str, str | None, int | None, str, str | None, str], SourceCatalogStore]] = {}
        self._lock = threading.Lock()

    def _signature(self, source: DataSource) -> tuple[str, str | None, int | None, str, str | None, str]:
        return (
            source.provider.value,
            source.host,
            source.port,
            source.database_name,
            source.username,
            source.secret_ref.uri,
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
            db_url = build_in_db_url(source, self._resolver, pg_schema=self._pg_schema)
            meta_db = MetadataDatabase(db_url)
            self._ensure_dedicated_schema(meta_db.engine)
            meta_db.create_schema()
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
