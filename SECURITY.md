# Security Policy

## Supported Versions

Only the latest release on `main` receives security updates.

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities.
Report vulnerabilities privately to the repository maintainers with:

- Affected component / file / version
- Minimal reproduction steps (using a synthetic SQLite database)
- Impact assessment

## Security Model

1. **Read-only by design:** AI-generated and MCP SQL passes SQLGlot AST validation (`single_statement`, `read_only_root`, forbidden DDL/DML/function/recursive-CTE checks, internal `_udb_*` table denial, and schema verification) before execution in a read-only database session with execution timeouts and row fetch caps.
2. **Authentication:** Set `UDB_API_TOKENS` in any networked or production deployment. Set `UDB_ENVIRONMENT=prod` (or `UDB_ALLOW_LOCAL_NO_AUTH=false`) to fail closed on missing tokens. Both `/api/v1/*` and `/mcp/` enforce bearer tokens when `UDB_API_TOKENS` is configured.
3. **Secrets:** Never commit `.env` or `.udb/`. Database passwords use `env://` or `file://` references restricted to `UDB_SECRET_FILES_DIR`.
4. **AI privacy:** By default, zero raw source rows are sent to AI providers (Code Summary mode). Sending sample rows (`ai_summarize=true`) is strictly opt-in and labeled in the UI.
5. **SSRF guard:** AI provider `base_url` values only allow `http`/`https`, always block link-local/cloud-metadata addresses (`169.254.0.0/16`, etc.), and block private RFC1918 LAN targets unless `UDB_ALLOW_PRIVATE_AI_URLS=true`.
6. **Least privilege:** Always connect source databases using a dedicated read-only account whenever possible (`in_db` metadata mode requires DDL/DML only for `_udb_*` catalog tables; use `separate` mode for strict read-only source DBs).
