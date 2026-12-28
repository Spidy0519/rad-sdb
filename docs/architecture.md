# UDIP — AI Architecture & Co-Located Metadata Storage Guide

## 1. Guiding Principle

> **Discover deterministically. Store structurally. Interpret semantically. Validate with evidence. Let AI use only trusted context.**

The AI agent is an **optional read-only layer** (`src/rad_sdb/agent/`, extra `rad-sdb[agent]`). The metadata catalog, scanners, diffing, API, SDK, CLI, and Django dashboard all work completely without any LLM.

---

## 2. Where Metadata Is Stored (Co-Located In-DB Architecture)

UDIP defaults to **`storage_mode = "in_db"`**, storing all discovered metadata directly inside each connected source database in a dedicated internal namespace — **without touching business tables or business rows**:

| Database Engine | Internal Namespace | Example |
|---|---|---|
| **SQLite** | `_udb_*` table prefix | `app.db:_udb_*` |
| **MySQL / MariaDB** | `_udb_*` table prefix | `my_database._udb_*` |
| **PostgreSQL / SQL Server** | Dedicated `udb_meta` schema | `mydb.udb_meta._udb_*` |

A tiny pointer-only file **`~/.rad/connections.json`** (override with `RAD_HOME`) stores *only* `DataSource` connection pointers + `SecretRef` URIs (**zero** catalog metadata, **zero** plaintext passwords).

> **Separate metadata mode (for strict read-only source DBs):** Set `UDB_STORAGE_MODE=separate` to use a separate `UDB_METADATA_DB_URL` database (default `~/.rad/metadata.db`).

### Internal Metadata Tables (18 Tables in `src/rad_sdb/storage/models.py`)

| Table | Purpose |
|---|---|
| `_udb_workspaces` | Tenant/workspace boundaries (`id`, `name`, `created_at`). |
| `_udb_data_sources` | Connection metadata (`provider`, `host`, `port`, `database_name`, `username`, `secret_ref_uri`, `read_only_verified`, `active_snapshot_id`). |
| `_udb_scan_runs` | Audit log of every scan execution (`status`, `trigger`, `snapshot_id`, `error_message`). |
| `_udb_scan_jobs` | Worker queue for manual/scheduled scan jobs. |
| `_udb_snapshots` | Immutable versioned catalog headers (`version_number`, `status`, `content_hash`, `object_count`, `column_count`). |
| `_udb_schema_objects` | Discovered business tables/views per snapshot (**self-excludes `_udb_*` and `udb_meta`**). |
| `_udb_column_defs` | Columns, data types, normalized types, PK flags, defaults, comments, enums, hashes. |
| `_udb_constraint_defs` | Primary keys, foreign keys, unique and check constraints. |
| `_udb_index_defs` | Indexes, uniqueness flags, and partial-index expressions. |
| `_udb_snapshot_diffs` | Cached diffs (`added`/`removed`/`changed`) and uncertain rename candidates. |
| `_udb_reference_model_versions` | Versioned YAML/JSON Reference Models (`concepts_json`, `content_hash`). |
| `_udb_mapping_candidates` | Column-to-concept mappings (`candidate`/`needs_review`/`approved`/`rejected`/`stale`). |
| `_udb_mapping_evidence` | Separate immutable evidence rows justifying each match. |
| `_udb_review_decisions` | Audit log of human approvals, rejections, and reassignments. |
| `_udb_schema_fingerprints` | Lightweight live DDL hash for **automatic schema-drift detection**. |
| `_udb_search_index` | Pre-tokenized SQL search index (`table`, `column`, `prefix`, `concept`) for **minimal-token AI retrieval**. |
| `_udb_chat_sessions` | Isolated per-connection AI chat threads. |
| `_udb_chat_turns` | Messages, generated SQL, trace metrics, and token counts per thread. |

### Dual-Session Safety Boundary
- **Metadata writes (`_udb_*` / `udb_meta.*`):** Performed exclusively by `InDBCatalogManager` (`src/rad_sdb/storage/in_db_manager.py`).
- **Schema introspection & AI `SELECT` execution:** Always strictly read-only (`mode=ro` + `PRAGMA query_only=ON`, `SET SESSION TRANSACTION READ ONLY`, `default_transaction_read_only = on`).
- **Self-exclusion:** Connectors always ignore `_udb_*` and `udb_meta` during discovery and fingerprinting.
- **SQL guard:** `src/rad_sdb/agent/sql_guard.py` explicitly rejects any AI SQL touching `_udb_*` or `udb_meta.*`.

---

## 3. End-to-End AI Query Flow (Minimal-Token Retrieval + Auto Drift Check)

```mermaid
flowchart TD
    U["User question in AI Chat (/chat/) or POST /api/v1/sources/{id}/ask"]
    D{"Auto DDL Fingerprint Check\n(_udb_schema_fingerprints)"}
    R["Auto-rescan into new immutable snapshot\n+ diff + revalidate + rebuild _udb_search_index"]
    I["SQL-side Lookup in _udb_search_index\n(tokens + 4-char prefixes + approved concepts)"]
    C["Compact DDL-lite Context Packet\nmax 8 tables / 4500 chars • 1-hop FK expansion • NO raw rows"]
    A{"Ambiguous bare term?\n(e.g. 'grade' or 'class')"}
    Q["Return Clarifying Question + clickable options"]
    L["Hot-Swapped AI Provider (src/rad_sdb/agent/providers.py)\nLocal Planner | OpenAI | Anthropic | Groq | DeepSeek | Gemini | Ollama | HuggingFace | Qwen | Custom"]
    G["SQLGlot AST Safety Guard (src/rad_sdb/agent/sql_guard.py)\n1 stmt • SELECT/UNION only • no DDL/DML • blocks _udb_*/udb_meta • LIMIT cap"]
    B["Reject & return exact reason"]
    E["Read-Only Executor (src/rad_sdb/agent/executor.py)"]
    O["Return SQL + rows + Trace telemetry\n(Tables Sent, ~Est. Tokens, Tokens Saved %, Drift Check)"]

    U --> D
    D -- Drifted --> R --> I
    D -- Clean --> I
    I --> C --> A
    A -- Yes --> Q
    A -- No --> L --> G
    G -- Fail --> B
    G -- Pass --> E --> O
```

### Minimal-Token Retrieval Behavior
On large multi-hundred-table ERP databases, `_udb_search_index` ranks the relevant tables (with a shorter canonical entity tie-breaker ahead of child tables), expands 1-hop foreign keys, and sends only the top `8` tables (capped at `4,500` chars) to the LLM instead of the full schema. Any detected DDL fingerprint change triggers an automatic snapshot refresh while preserving historical snapshots and business data untouched.

---

## 4. Where Secrets & AI Keys Live (Never in `_udb_*` or `.udb/connections.json`)

| Secret Type | Storage Location | Persisted to Disk? |
|---|---|---|
| **Source DB password** | External env var / file referenced by `secret_ref_uri` (`env://`, `file://`, `none://`) | **No** |
| **AI Provider API key** | `SecretVault` (OS keyring if `keyring` extra installed, else Fernet-encrypted `~/.rad/secrets.enc`), local gitignored `.env`, or OS env var | **Yes (encrypted / `.env`, gitignored)** |
| **AI Provider non-secret config** | `~/.rad/ai_providers.json` (provider order, active model, base URL, failover flag) | **Yes (gitignored, zero keys)** |
