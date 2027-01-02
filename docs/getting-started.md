# UDIP — Complete Working, Startup, Connection & AI Flow Guide

> **Universal Database Intelligence Platform (UDIP)**  
> *Discover deterministically. Store structurally. Interpret semantically. Validate with evidence. Let AI use only trusted context.*

---

## 1. How the Software Works

UDIP is split into clean, separated layers so your **source databases**, **metadata catalog**, **web UI**, and **AI provider** never tangle together:

```mermaid
flowchart LR
    UI["Django Dashboard\n(http://127.0.0.1:8080)\nHTML / CSS / JS"]
    CLI["udb CLI / Python SDK\n(UDBClient)"]
    API["FastAPI Backend\n(http://127.0.0.1:8000)\n/api/v1/*"]
    REG["Pointer Registry\n.udb/connections.json\n(no metadata, no passwords)"]
    SRC[("Source Databases\nSQLite / MySQL / PostgreSQL / SQL Server\n+ Co-located _udb_* / udb_meta catalog")]
    AI["Hot-Swapped AI Provider\n(Local Planner / Gemini / OpenAI / Anthropic / Groq / DeepSeek / Ollama)"]

    UI --> API
    CLI --> API
    API --> REG
    API -- "Read-only scan/SELECT + _udb_* metadata" --> SRC
    API -- "Minimal-token DDL-lite (NO raw rows)" --> AI
```

| Part | Role |
|---|---|
| **Django Dashboard (`:8080`)** | Dark RAD-SDB UI for connecting databases, exploring schemas, viewing diffs & FK graphs, importing Reference Models, reviewing semantic mappings, hot-swapping AI APIs, and chatting. Calls FastAPI exclusively via `UDBClient`. |
| **FastAPI API (`:8000`)** | Owns workspaces, source registry, scanning, immutable snapshots, diffing, auto schema-drift detection, Reference Model matching, review queue, minimal-token context builder, hot-swap AI config, and read-only SQL execution. Interactive docs at `/docs`. |
| **Co-Located Metadata (`_udb_*` / `udb_meta`)** | Stored directly inside each connected database (18 tables: snapshots, objects, columns, constraints, indexes, diffs, reference models, mappings, evidence, review decisions, `_udb_schema_fingerprints`, `_udb_search_index`, `_udb_chat_sessions`, `_udb_chat_turns`). `.udb/connections.json` stores only pointers & `SecretRef` URIs. **Never stores raw source rows or plaintext passwords.** |
| **Source Databases** | Your own MySQL, PostgreSQL, SQL Server, or SQLite databases. Business tables are never modified. |
| **Optional AI Layer (`src/rad_sdb/agent/`)** | Retrieves only the top relevant tables (default max `8` / `4,500` chars) via `_udb_search_index`, checks live DDL fingerprint drift, and generates SQLGlot AST-validated read-only `SELECT` queries. |

---

## 2. How to Start the Software

### Quick Start (Recommended)
```bash
uv tool install rad-sdb
# or: pip install rad-sdb
rad
```
`rad` starts the FastAPI API, MCP endpoint (`/mcp/`), and Django Dashboard together on **one local port** (`http://127.0.0.1:8000` by default; auto-picks the next free port if busy). SQLite, MySQL (`pymysql`), and PostgreSQL (`psycopg[binary]`) drivers are included by default.

### From Source (Development)
```powershell
uv sync --extra mcp --extra dev
uv run rad
```
*(Legacy dual-port dev launcher: `uv run --no-sync python run_server.py` starts FastAPI on `:8000` and Django on `:8080`.)*

> **Security tip:** Connect with a **read-only database user** (`SELECT`-only on business tables). If you cannot grant `CREATE TABLE` for `_udb_*` / `udb_meta`, run with `UDB_STORAGE_MODE=separate` so metadata stays inside `~/.rad/metadata.db` (or `UDB_METADATA_DB_URL`).

> **Expanded Providers & Custom Connections:** See [Database Connection & Provider Guide](database-connections.md) for all 30 supported databases (MariaDB, Neon, Supabase, RDS, Aurora, Cloud SQL, AlloyDB, Azure SQL/PG/MySQL, PlanetScale, CockroachDB, TiDB, DuckDB, Snowflake, Databricks, BigQuery, Redshift, ClickHouse, Trino, Presto, Oracle, Db2, Firebird, SAP HANA, Teradata) plus Custom URL / Manual connections.

Press **`Ctrl+C`** to stop the server.

---

## 3. How to Connect a Database

Open **`http://127.0.0.1:8080/connections/`** (or click **`+ Add Connection`** in the top toolbar).

### Two-Step Connection Wizard
1. **Step 1 — Provider:** Pick **SQLite**, **MySQL**, or **PostgreSQL**, then click **`Continue →`**.
2. **Step 2 — Configure:** Fill details and click **`Save Connection →`**.

### Exact Settings by Database Type

| Field | SQLite | MySQL (local XAMPP) | MySQL (with password) | PostgreSQL | SQL Server |
|---|---|---|---|---|---|
| **Provider** | `SQLite` | `MySQL` | `MySQL` | `PostgreSQL` | `SQL Server` |
| **Connection Name** | `my-sqlite` | `my-local-db` | `my-mysql` | `my-postgres` | `my-mssql` |
| **Database Name / Path** | `path/to/database.db` | `<db_name>` | `<db_name>` | `<db_name>` | `<db_name>` |
| **Host** | *(hidden)* | `127.0.0.1` | `<host>` | `<host>` | `<host>` |
| **Port** | *(hidden)* | `3306` | `3306` | `5432` | `1433` |
| **Read-Only Username** | *(hidden)* | `root` *(or `readonly_user`)* | pick from dropdown or `Custom…` | `postgres` *(or custom)* | `sa` *(or custom)* |
| **Secret Reference** | `none://` | `none://` | `env://MYSQL_PASSWORD` | `env://PG_PASSWORD` | `env://MSSQL_PASSWORD` |

> **Important:** If you use `env://MYSQL_PASSWORD` or `env://PG_PASSWORD`, set the environment variable in the **same PowerShell window** before running `run_server.py`:
> ```powershell
> $env:MYSQL_PASSWORD="your_password"
> uv run --no-sync python run_server.py
> ```
> Never enter plaintext database passwords into the catalog.

### After Saving a Connection
1. Click **`Test Connection`** — verifies connectivity and checks whether the DB account is read-only.
2. Click **`Scan Now`** — discovers schemas, tables, views, columns, keys, constraints, and indexes into a **new immutable snapshot**. If a scan fails, your previous `active` snapshot stays untouched.
3. Open:
   - **DB Explorer** (`/snapshots/<id>/catalog/`) — 3-column browser (`Tables` | `Schema / Constraints / Indexes` | `Semantic Inspector`).
   - **Schema Diff** (`/sources/<id>/diff/`) — shows `added`, `removed`, `changed`, and uncertain `possible rename` candidates.
   - **FK Graph** (`/snapshots/<id>/graph/`) — interactive SVG foreign-key diagram.
   - **Reference Models** (`/models/`) — import YAML/JSON business ontologies.
   - **Review Queue** (`/review/`) — inspect separate evidence records and approve/reject mappings.
   - **Monitoring** (`/overview/`, `/runs/`) — metrics, charts, and trace-style scan run history.
   - **Quick Search** — press **`Ctrl+K`** (or **`⌘K`**) from any page.

---

## 4. How the AI Flow Works

### Step 1 — Hot-Swap Your AI Provider (`/ai/`)
1. Open **`http://127.0.0.1:8080/ai/`** (or click the live green provider pill in the top-right toolbar).
2. On the **`Connection`** tab, pick a provider card:
   - **Local Planner** *(zero API key, offline deterministic planner)*
   - **Gemini** *(default model: `gemini-3.5-flash-lite`)*
   - **Groq** *(default model: `openai/gpt-oss-120b`)*
   - **OpenAI** *(`gpt-5.4-mini`)*
   - **Anthropic** *(`claude-sonnet-5-6`)*
   - **DeepSeek** *(`deepseek-flash`)*
   - **Ollama** *(local `http://127.0.0.1:11434/v1`, no key)*
   - **HuggingFace**, **Qwen**, or **Custom API**
3. Click **`Continue →`**, pick a model from the dropdown (or click **Refresh Models**), paste an API key (saved to local gitignored `.env`) or specify `env://...`, and click **`Save & Test →`**.
4. Use **Connected AI APIs** to reorder priority, toggle **Auto-Failover**, edit, or remove providers.

### Step 2 — Ask Questions in AI Chat (`/chat/`)

```mermaid
flowchart TD
    Q["1. User asks question\n(e.g. 'HREM-2026-00892 find full details')"]
    PIN["2. Pin snapshot_id + approved Reference Model version"]
    PRUNE["3. Relevant-Table Context Pruning\nRanks tables & columns for the question\n(top 12 tables + only their FK joins — prevents 528-table timeouts)"]
    AMB{"4. Ambiguous bare term?\n(e.g. 'grade' / 'class')"}
    CLAR["Return Clarifying Question\nwith clickable options"]
    LLM["5. Call hot-swapped AI provider\nwith METADATA-ONLY prompt (zero raw rows sent)"]
    AST["6. SQLGlot AST Safety Guard\n• 1 statement only\n• SELECT / UNION only\n• Zero DDL/DML/command nodes\n• Zero dangerous functions\n• Every table & column verified in pinned snapshot\n• LIMIT auto-capped (<= max_rows)"]
    EXEC["7. Execute on Read-Only DB Session\nSQLite mode=ro | MySQL READ ONLY | Postgres read_only=on"]
    OUT["8. Show Result Tabs\nResponse | Data Table | Visualize (SVG chart) | Trace\n(Raw rows are NOT saved to metadata DB)"]

    Q --> PIN --> PRUNE --> AMB
    AMB -- Yes --> CLAR
    AMB -- No --> LLM --> AST
    AST -- Pass --> EXEC --> OUT
    AST -- Fail --> BLK["Blocked / Error with exact reason"]
```

### Example Queries to Try
- `List all tables in the database`
- `Show the row counts for each table`
- `What columns exist in the primary table?`
- `Show me the most recent records`

---

## 5. Quick Troubleshooting

| Error | Fix |
|---|---|
| `MySQL driver not installed` | Upgrade to `rad-sdb>=0.1.1` (includes `pymysql` and `psycopg[binary]` by default), or install optional extras (`mssql`, `snowflake`, `databricks`, `keyring`, `mcp`). |
| `Environment variable ... not set: MYSQL_PASSWORD` | Set **Secret Reference** to `none://` for passwordless local MariaDB, or set `$env:MYSQL_PASSWORD="..."` before starting `run_server.py`. |
| `Access denied for user 'readonly_user'` | Pick **`root`** from the **Read-Only Username** dropdown (or create `readonly_user` with `GRANT SELECT`). |
| `Can't connect to MySQL server on 127.0.0.1` | Start your MySQL/MariaDB service (e.g. XAMPP) and verify host & port (`3306` by default). |
| `Groq 404 Not Found` | Select an active model from the **Refresh Models** dropdown in `/ai/` (deprecated model IDs return 404). |
| `timed out` on large DBs | Restart `rad` to reload schema context pruning and query timeouts. |

---

## 6. Related Docs
- [AI Architecture & Metadata Storage](architecture.md)
- [RAD-SDB UI Specification](ui-design-spec.md)
- [ADR 0004: Native Implementation](adr/0004-native-implementation.md)
