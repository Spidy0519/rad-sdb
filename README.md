# RAD-SDB

> *Discover deterministically. Store structurally. Interpret semantically. Validate with evidence. Let AI use only trusted context.*

Open-source (**MIT**) database intelligence platform that connects to multiple databases, discovers schemas and relationships, stores immutable versioned snapshots, hot-swaps AI providers, and provides a safe read-only AI chat + MCP server on **one local port**.

## Quick Start (3 Steps)

```bash
# 1. Install (works out of the box on Windows, macOS & Linux)
uv tool install rad-sdb
# or: pip install rad-sdb
# or (auto-installs Python 3.12 too): uv tool install --python 3.12 rad-sdb

# 2. Launch (starts API + MCP + Web UI on ONE local port and opens your browser)
rad
```

### Troubleshooting on Another Computer

```bash
rad doctor               # Check Python, packages, DB drivers, ~/.rad, port, and local AI
```

### Docker (Zero Python Setup)

```bash
docker build -t rad-sdb .
# Generate a strong random token first:
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
docker run -p 127.0.0.1:8000:8000 -e UDB_API_TOKENS='{"<GENERATED_STRONG_TOKEN>":{"user_id":"admin","workspace_ids":["ws_default"],"roles":["admin"]}}' rad-sdb
```

### CLI Options

```bash
rad --port 8080          # Custom local port (default: 8000; auto-picks free port if busy)
rad --no-browser         # Do not auto-open browser (SSH / headless servers)
rad --version            # Print version and exit
rad doctor               # Run environment diagnostics
rad --host 0.0.0.0       # Network bind (set UDB_API_TOKENS first!)
```

### Included & Optional Database Drivers

SQLite, **MySQL / MariaDB** (`pymysql`), and **PostgreSQL** (`psycopg[binary]`) drivers are included in the base installation so plain `pip install rad-sdb` / `uv tool install rad-sdb` works out of the box.

Optional extras:

```bash
pip install "rad-sdb[mssql]"        # SQL Server
pip install "rad-sdb[snowflake]"    # Snowflake (key-pair or OAuth)
pip install "rad-sdb[databricks]"   # Databricks SQL & Unity Catalog (PAT or OAuth)
pip install "rad-sdb[keyring]"      # Store secrets in OS Keyring
pip install "rad-sdb[mcp]"          # Streamable HTTP & stdio MCP server SDK
```

> **Single connected database & read-only business queries:**
> - **Default (`UDB_STORAGE_MODE=in_db`):** RAD-SDB automatically initializes and stores all internal **metadata, AI chat history, follow-ups, and memory** inside dedicated `_udb_*` tables (or `udb_meta` schema on PostgreSQL/MSSQL) in the **same connected database**. Business tables remain strictly **read-only** (`SELECT`-only AST-guarded). Grant `CREATE`/`INDEX`/`SELECT`/`INSERT`/`UPDATE`/`DELETE` **only** on `_udb_%` / `udb_meta` (or set a dedicated `storage_username` writer credential).
> - **No silent separate DB:** RAD-SDB does not silently create `metadata.db` or `chat.db`. Legacy `UDB_STORAGE_MODE=separate` requires explicit opt-in (`UDB_ALLOW_LEGACY_SEPARATE=true`).
> - **API-key-only external apps:** External apps only need a `rad_pk_...` key with `from rad_sdb import RADClient` (`rad.chat(message=..., session_id=...)`) — zero DB credentials or AI keys required in the external app.

## Security Highlights

- **Read-only by design:** DB read-only sessions + SQLGlot AST parser with **per-dialect function allow-lists**, blocking DDL/DML, multi-statements, recursive CTEs, and dangerous functions.
- **Timeouts & cancel:** Per-dialect query timeouts, row caps, and active cancellation (`POST /api/v1/queries/{query_id}/cancel`).
- **Encrypted secrets at rest:** `SecretVault` prefers the OS keyring (`keyring` extra) with Fernet-encrypted fallback under `~/.rad/secrets.enc`.
- **Privacy & PII masking:** Zero raw rows are sent to AI providers by default. Opt-in AI summaries mask PII columns/patterns (`email`, `phone`, `SSN`, `card`, `password`, tokens) and respect server-enforced `UDB_DISABLE_ROW_SHARING=true`.
- **Safe local defaults:** Binds to `127.0.0.1` by default, `DEBUG=False`, `TrustedHostMiddleware`, same-origin CORS, CSRF protection, SSRF guard on AI URLs, and bearer-token auth on both `/api/v1/*` and `/mcp/`.

## Data Directory

User config, connection pointers, encrypted vault, and optional local metadata DB live in **`~/.rad/`** (override with `RAD_HOME`). Every fresh install starts clean. Migration from a legacy `./.udb/` directory is opt-in (`RAD_MIGRATE_LEGACY=1`) and non-destructive.

## Development

```bash
uv sync --all-extras
uv run pytest -q
uv run ruff check src tests
uv run mypy src
```

## Documentation

- [Getting Started Guide](https://github.com/Spidy0519/rad-sdb/blob/main/docs/getting-started.md)
- [Architecture & Metadata Storage](https://github.com/Spidy0519/rad-sdb/blob/main/docs/architecture.md)
- [UI Design Specification](https://github.com/Spidy0519/rad-sdb/blob/main/docs/ui-design-spec.md)
- [Architecture Decision Records](https://github.com/Spidy0519/rad-sdb/tree/main/docs/adr/)
- [Security Policy](https://github.com/Spidy0519/rad-sdb/blob/main/SECURITY.md)
- [Contributing](https://github.com/Spidy0519/rad-sdb/blob/main/CONTRIBUTING.md)
- [Changelog](https://github.com/Spidy0519/rad-sdb/blob/main/CHANGELOG.md)
- [License (MIT)](https://github.com/Spidy0519/rad-sdb/blob/main/LICENSE)
