# Unified Source Database Storage Architecture

> **Scope & Status:** This document describes the **actual implemented** storage architecture in RAD-SDB. It distinguishes accurately between **relational databases supporting co-located `_udb_*` tables**, **analytical/document sources using sidecar catalogs**, and **`UDB_STORAGE_MODE=separate` vs `UDB_STORAGE_MODE=in_db`**.

---

## 1. Architecture Overview

RAD-SDB uses the **connected database (`UDB_STORAGE_MODE=in_db`) as the default and mandatory operational storage** for metadata, chat history, follow-ups, and memory:

| Store | What Lives Here | Notes |
|---|---|---|
| **Connected Source DB (`_udb_*` / `udb_meta._udb_*`)** | All 16 metadata/semantic tables + `_udb_chat_sessions`, `_udb_chat_turns`, `_udb_memory_summaries`, `_udb_memory_context` | Auto-initialized idempotently on connect; business tables stay strictly read-only to AI queries. |
| **Protected Control Plane (`control.db`)** | `projects`, hashed `project_api_keys`, `project_table_permissions`, `project_user_policies`, `project_ai_configs`, `project_request_logs`, `project_audit_logs` | Minimum security & project-management records only — never operational metadata or chat in normal mode. |
| **Non-SQL / Warehouse Engines** | MongoDB, Snowflake, Databricks | Cannot host relational `_udb_*` SQL tables transparently; fail loudly unless explicitly opted into `UDB_ALLOW_SIDECAR_CATALOG=true` or `extra_options.allow_sidecar_catalog=true`. |
| **Legacy `separate` mode** | Disabled by default | Requires explicit `UDB_ALLOW_LEGACY_SEPARATE=true` during migration only. Migrate safely with `rad migrate-in-db` (dry-run by default; `--apply` copies idempotently without deleting legacy files). |

> **No silent fallback:** When `UDB_STORAGE_MODE=in_db` is active and a connected source database cannot initialize `_udb_*` tables (e.g., `CREATE command denied`), RAD-SDB raises an explicit error listing missing privileges and the exact `GRANT` SQL template. It **never** silently redirects writes to a separate database.

---

## 2. Why Co-Locate Metadata & Memory (`in_db`)
- **Single source of truth** per connected database: backup, restore, and retention follow the database itself.
- **Built-in AI Chat & External API parity**: both read and write the exact same `_udb_chat_sessions`, `_udb_chat_turns`, `_udb_memory_summaries`, and `_udb_memory_context` tables inside that database.
- **Strict isolation**: switching databases immediately switches metadata, search index, and conversation history.

---

## 3. Metadata Storage Architecture
Co-located inside the connected source DB (SQLite, MySQL/MariaDB, PostgreSQL `udb_meta` schema, MSSQL `udb_meta` schema):
- `_udb_workspaces`
- `_udb_data_sources`
- `_udb_scan_runs`
- `_udb_snapshots`
- `_udb_schema_objects`
- `_udb_column_defs`
- `_udb_constraint_defs`
- `_udb_index_defs`
- `_udb_snapshot_diffs`
- `_udb_scan_jobs`
- `_udb_reference_model_versions`
- `_udb_mapping_candidates`
- `_udb_mapping_evidence`
- `_udb_review_decisions`
- `_udb_schema_fingerprints`
- `_udb_search_index`

---

## 4. Chat History & Memory Storage Architecture
Managed inside the **same** database (`src/rad_sdb/storage/models.py` & `src/rad_sdb/storage/in_db_manager.py`):

### `_udb_chat_sessions`
| Column | Type | Purpose |
|---|---|---|
| `id` | `VARCHAR(64)` PK | Internal session ID (`cses_...` or built-in session ID) |
| `workspace_id` | `VARCHAR(64)` | Workspace scope |
| `source_id` | `VARCHAR(64)` | Connected DB scope |
| `project_id` | `VARCHAR(64)` | External project ID (`""` for built-in AI Chat) |
| `user_id` | `VARCHAR(128)` | External user ID (`"_admin"` for built-in AI Chat) |
| `external_session_id` | `VARCHAR(128)` | Caller-visible session ID |
| `title` | `VARCHAR(200)` | Conversation title (auto-derived or renamed) |
| `status` | `VARCHAR(32)` | `active` |
| `message_count` | `INTEGER` | Total messages (user + assistant) |
| `last_message_preview` | `VARCHAR(500)` | Latest message snippet |
| `last_message_at` | `DATETIME` | Timestamp of latest exchange |
| `created_at` / `updated_at` | `DATETIME` | Creation & last-update timestamps |

Index: `ix_udb_cs_scope_upd (workspace_id, project_id, user_id, updated_at)`.

### `_udb_chat_turns`
Stores each paired `(question, assistant_content)` exchange with monotonic `seq`, `idempotency_key`, `sql`, `referenced_tables_json`, `response_summary`, `structured_json`, `table_meta_json`, `trace_json`, `snapshot_id`, `provider_used`, `model_used`, token metrics, `duration_ms`, and `reasoning_steps_json`.

Indexes: `ix_udb_ct_sess_seq (session_id, seq)`, `ix_udb_ct_sess_idemp (session_id, idempotency_key)`.

### `_udb_memory_summaries`
Rolling deterministic conversation summaries persisted for long sessions (`> 6` turns): `id`, `session_id` (FK `ON DELETE CASCADE`), `workspace_id`, `source_id`, `project_id`, `user_id`, `summary`, `covered_from_seq`, `covered_to_seq`, `updated_at`.

### `_udb_memory_context`
Persistent context & memory snapshot metadata: `id`, `session_id` (FK `ON DELETE CASCADE`), `workspace_id`, `source_id`, `project_id`, `user_id`, `context_key` (unique with `session_id`), `context_value_json` (`last_tables`, `last_snapshot_id`, `last_seq`), `snapshot_id`, `updated_at`.

---

## 5. Database Initialization Process
When `InDBCatalogManager.get_store(source)` connects to a source DB:
1. Resolves internal storage URL (`storage_username` / `storage_secret_ref` if configured, otherwise `username` / `secret_ref`).
2. Creates dedicated schema if applicable (`udb_meta` for PostgreSQL/MSSQL).
3. Runs `MetadataDatabase.create_schema()`: creates missing `_udb_*` tables idempotently and adds missing additive columns to existing `_udb_chat_sessions` / `_udb_chat_turns` rows without dropping data.
4. Registers the canonical source record.
5. On failure, disposes the engine and raises `ValidationError` detailing missing permissions and the exact `GRANT` SQL template (no fallback DB used).

---

## 6. Migration Strategy
- `MetadataDatabase.create_schema()` inspects live columns via SQLAlchemy `inspect()` and runs dialect-safe `ALTER TABLE ... ADD COLUMN ...` only for missing columns.
- Existing metadata and historical `_udb_chat_sessions` / `_udb_chat_turns` rows are preserved intact.
- Legacy external chat histories (e.g., MariaDB `simple_chat`) can be imported idempotently via `POST /api/v1/projects/{project_id}/sessions/import`.

---

## 7. Database Permissions & Read/Write Security Model
Business query execution remains strictly **read-only** (`SELECT`-only SQLGlot AST validated).

For `_udb_*` internal storage in `in_db` mode, configure a **dedicated least-privilege writer credential** on the source:
- `extra_options.storage_username`
- `extra_options.storage_secret_ref` (`vault://...`, `env://...`, or `file://...`)

`POST /api/v1/sources/{source_id}/storage-check` validates `CREATE`, `SELECT`, `INSERT`, `UPDATE`, and `DELETE` privileges without touching business tables.

### Example Least-Privilege Grant Templates
- **MySQL / MariaDB:**
  ```sql
  GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, INDEX, ALTER
  ON `<database>`.`_udb_%` TO '<storage_user>'@'localhost';
  FLUSH PRIVILEGES;
  ```
- **PostgreSQL:**
  ```sql
  CREATE SCHEMA IF NOT EXISTS "udb_meta" AUTHORIZATION "<storage_user>";
  GRANT USAGE, CREATE ON SCHEMA "udb_meta" TO "<storage_user>";
  ```
- **SQL Server (MSSQL):**
  ```sql
  GRANT CREATE TABLE TO [<storage_user>];
  GRANT SELECT, INSERT, UPDATE, DELETE, ALTER ON SCHEMA::[udb_meta] TO [<storage_user>];
  ```

---

## 8. Multi-Project, Multi-User, Multi-Session & Multi-DB Isolation
- **Project isolation:** `project_id` is always derived from the verified `rad_pk_...` API key — never trusted from request payloads.
- **User isolation:** `user_id` is strictly enforced (`signed_hmac` projects verify `X-RAD-User-Id` HMAC-SHA256 signatures and ignore caller query/body `user`).
- **Session isolation:** scoped by `(workspace_id, source_id, project_id, user_id, external_session_id)`.
- **Database isolation:** each connected DB owns its own `_udb_*` tables and `ConnectionMemoryStore` namespace.

---

## 9. Request Flows
- **Built-in AI Chat:** `POST /api/v1/sources/{source_id}/ask` → loads `_udb_chat_turns` + live snapshot metadata → SQLGlot validation → read-only execution → saves turn in `_udb_chat_sessions` / `_udb_chat_turns`.
- **External Project API:** External app → `Authorization: Bearer <rad_pk_...>` → resolves project's bound `source_id` → hydrates memory from `_udb_chat_turns` + `_udb_memory_summaries` → runs ask pipeline → saves exchange atomically into `_udb_chat_turns`, `_udb_memory_summaries`, and `_udb_memory_context` → filters output by Access Policy (`expose_response`, `expose_sql`, `expose_tables`, `expose_structure`, `expose_trace`).

---

## 10. Database Compatibility Limitations
- **Direct co-located `_udb_*` storage (`in_db`):** SQLite, MySQL, MariaDB, PostgreSQL, and SQL Server (when write permissions are granted to `_udb_*` / `udb_meta`).
- **Sidecar read-only catalog (`~/.rad/catalogs/<source_id>.db`):** Analytical warehouses and document stores (`snowflake`, `databricks`, `mongodb`, and `custom` non-relational connections) automatically use an isolated per-source SQLite sidecar because those target platforms should not receive OLTP `_udb_*` tables.
- **Control-plane registry (`projects`, API key hashes, audit logs):** always remains in `ControlDatabase` (`.udb/control.db`) so customer databases never hold platform-wide API key hashes or admin audit trails.

---

## 11. Testing, Verification & Troubleshooting
- Run `pytest tests/integration/test_unified_in_db_memory.py` — inspects actual SQLite source DB tables directly to verify metadata, chat sessions, turns, rolling summaries, context snapshots, idempotency, isolation, restart recovery, and zero writes to `project_chat_messages`.
- Run `POST /api/v1/sources/{source_id}/storage-check` to diagnose missing privileges before enabling `UDB_STORAGE_MODE=in_db`.
- **Backup & Recovery:** Backing up the connected source database (or sidecar `~/.rad/catalogs/<source_id>.db`) preserves all metadata, catalog snapshots, chat history, summaries, and context snapshots together.
- **Common error — `CREATE command denied`:** Either grant `_udb_%` privileges to a dedicated `storage_username` / `storage_secret_ref` writer credential, or stay in `UDB_STORAGE_MODE=separate` if the source DB must remain strictly read-only.
