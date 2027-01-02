# Changelog

All notable changes to `rad-sdb` are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/).

## [0.1.4] - 2027-01-02

### Added
- API-key-only runtime Python SDK (`RADClient` and `RADChatResponse`, exported from `rad_sdb` and `rad_sdb.sdk`) for external applications using `/v1/chat/completions` and `/v1/sessions*`.
- Performance optimizations for `/v1/chat/completions`: persistent keep-alive `httpx.Client` pool in `OpenAICompatibleLLM`, bounded TTL `SnapshotObjectCache`, throttled `ProjectAPIKeyRepository.mark_used()` writes, leaner `limit=8` history hydration window, and `Server-Timing` header / `runtime_chat_timing` logs.
- Configurable chat retention (`UDB_CHAT_RETENTION_DAYS`, per-project `chat_retention_days`, `POST /api/v1/projects/{project_id}/sessions/prune`, and startup pruning for request logs and expired sessions).
- Data-minimization toggle `UDB_PERSIST_CHAT_SAMPLE_ROWS` and independent `MetadataDatabase.ensure_metadata_tables()` / `ensure_chat_tables()` initialization.
- Convenience `message` field support on `POST /v1/chat/completions` (while keeping OpenAI-compatible `messages`).

### Fixed
- Wired fenced `<untrusted_conversation_history>` into Ollama prompts (and SQL correction retries) for centralized project follow-up sessions.
- Passed `control_db_url` pointing to `~/.rad/control.db` in `rad` CLI so projects, keys, and chat history stay consistent across working directories.
- Hardened `_udb_chat_sessions` and `_udb_chat_turns` with DB-level unique constraints (`uq_udb_cs_scope`, `uq_udb_ct_sess_seq`, partial `uq_udb_ct_sess_idemp_nn`) and `IntegrityError` race recovery.
- Replaced raw one-time API key storage in Django's `signed_cookies` session with a server-side single-read TTL stash (`_stash_once_key` / `_pop_once_key`).
- Included `src/rad_sdb/storage/control_alembic/**` in wheel artifacts in `pyproject.toml`.

## [0.1.3] - 2027-01-02

### Added
- Multi-project external integration control plane (`projects`, hashed `project_api_keys`, table/column permissions, role policies, per-project AI configs, centralized chat memory, audit/request logs, `/v1/*` runtime APIs, and pure-Python `.xlsx`/CSV export).
- Projects Dashboard, Project Workspace (with Live Chat UI), and Integration Hub UI screens.
- Expanded database provider allowlist (`mysql`, `mariadb`, `mongodb`, `mssql`, `snowflake`, `databricks`, `custom`) with `vault://` secret references and MongoDB read-only query guard.

### Fixed
- Fixed cross-platform POSIX absolute SQLite/DuckDB URL parsing in `parse_custom_db_url()` (`sqlite:////tmp/...` → `/tmp/...`).
- Fixed Bandit `B608`/`B104` findings in MySQL fingerprint query, `in_db_manager.py`, `planner.py`, and CLI host checks.
- Hardened session cookie privacy (server-side single-read TTL stash for one-time API keys and diagnostic output), fail-closed `signed_hmac` role enforcement, per-IP `/v1/*` auth-failure rate limiting, and `1 MB` request body cap (`HTTP 413`).
- Updated `LICENSE` copyright to `Rahuman T` and fixed `CONTRIBUTING.md` repository URL.

## [0.1.2] - 2026-12-28

### Added
- Author metadata and `[project.urls]` (`Repository`, `Issues`, `Changelog`) in `pyproject.toml`.
- Comprehensive multi-dialect security test matrix (`tests/security/test_v012_security_matrix.py`) covering `DROP`, `DELETE`, `UPDATE`, `INSERT`, multi-statement queries, data-modifying CTEs, recursive CTEs, dangerous functions, normal `SELECT`s across all 6 dialects (`sqlite`, `mysql`, `postgres`, `mssql`, `snowflake`, `databricks`), PII masking, `disable_row_sharing`, and API/MCP token auth.

### Changed
- Synced package version to `0.1.2` across `pyproject.toml`, `rad_sdb.__version__`, FastAPI app, `rad` CLI, and MCP server (fixing stale `0.1.0` strings).
- Updated `README.md` with absolute GitHub URLs for PyPI rendering, localhost-bound Docker port (`127.0.0.1:8000:8000`) with random token generation guidance, accurate bundled vs optional driver list, opt-in `RAD_MIGRATE_LEGACY=1` migration note, and explicit recommendation to connect with a read-only database user.
- Updated `docs/getting-started.md` and `docs/architecture.md` to match the single-port `rad` CLI, `~/.rad/` data directory, and bundled MySQL/PostgreSQL drivers.
- Updated `.github/workflows/publish.yml` to trigger on GitHub release (`published`), build with `uv`, and publish directly via PyPI Trusted Publishing (`environment: pypi`, `id-token: write`, no API token).
- Simplified `.github/workflows/ci.yml` install step to `uv sync --extra mcp --extra dev`.
- Added `*.enc` and `.vault_key` to `.gitignore`.

### Security
- Fixed `_MCPAuthMiddleware` in `src/rad_sdb/apps/api/main.py` to fail closed (`HTTP 401`) on `/mcp/` when `UDB_API_TOKENS` is empty in production mode or when `allow_local_no_auth=False`, matching `/api/v1/*` behavior.

## [0.1.1] - 2026-12-27

### Fixed
- Bundled `pymysql` and `psycopg[binary]` into base dependencies so plain `pip install rad-sdb` / `uv tool install rad-sdb` connects to SQLite, MySQL, and PostgreSQL out of the box (kept `mysql` and `postgres` as compatibility extras).
- Caught `ModuleNotFoundError` during source creation to show the exact `pip install "rad-sdb[<provider>]"` command instead of a misleading `CREATE TABLE/INDEX permission` error.
- Stopped silent auto-migration of legacy `./.udb/` into `~/.rad/` (now opt-in via `RAD_MIGRATE_LEGACY=1`) so every fresh install starts 100% clean.
- Added a **Clear All** button in the AI Chat History panel to clear chat history and follow-up memory only for the selected database.

## [0.1.0] - 2026-12-27

### Added
- Official `rad-sdb` PyPI package under `src/rad_sdb/` with single-port `rad` launcher CLI (`--port`, `--host`, `--no-browser`, `--version`).
- Cross-platform `~/.rad/` home directory with non-destructive migration from legacy `./.udb/` and wheel-safe programmatic Alembic runner.
- Wheel-safe programmatic Alembic runner and clean zero-demo-data first run.
- Encrypted-at-rest `SecretVault` (OS `keyring` preferred with Fernet file fallback via `cryptography`).
- Deterministic PII masking (`mask_pii_for_ai`) and server-enforced `disable_row_sharing` before any cloud AI summarization.
- Per-dialect SQL function **allow-list** in `sql_guard.py`, recursive CTE blocking, MySQL conditional-comment blocking, and derived-table column validation.
- Cooperative & driver-level SQL query cancellation (`QueryCancellationRegistry` + `POST /api/v1/queries/{query_id}/cancel`) and per-dialect execution timeouts.
- Unified `DatabaseAdapter` facade (`test_connection`, `get_metadata`, `get_relationships`, `validate`, `execute`) and missing-FK heuristic `suggest_relationships()`.
- Optional `snowflake` (key-pair / OAuth) and `databricks` (PAT / OAuth, Unity Catalog) connectors.
- `TrustedHostMiddleware`, explicit CORS configuration, `/mcp/` bearer-token auth middleware, SSRF validation on AI `base_url`, and per-client rate limiting.
- Polished MCP Tools dashboard UI with consistent inline Lucide icons and equal-height cards.
- GitHub Actions 3-OS CI (`ubuntu-latest`, `windows-latest`, `macos-latest`) with `pip-audit`, `bandit`, `gitleaks`, and Trusted Publishing workflow (`.github/workflows/publish.yml`).
- `SECURITY.md`, `CONTRIBUTING.md`, `.env.example`, and `Dockerfile`.

### Fixed
- Fixed Django static file serving with `DEBUG=False` using `django.views.static.serve`.
- Fixed cross-workspace chat session IDOR, `.env` CRLF injection, arbitrary `file://` secret traversal, XSS in search palette and `|safe` JSON embeds (`|json_script`), MSSQL TLS default (`TrustServerCertificate=no`), SQLite `PRAGMA` quote escaping, and log redaction gaps.
