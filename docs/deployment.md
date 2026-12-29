# RAD-SDB Real-Time Server Deployment Guide

This guide documents how the owner-hosted **RAD-SDB Multi-Project Platform** runs in production on a Linux VPS or cloud VM, including required environment variables, reverse-proxy settings, and current scaling caveats.

## 1. Architecture on a Real Server

- **Reverse Proxy (Caddy or Nginx):** Terminates HTTPS (TLS 1.2/1.3) and routes:
  - `https://api.yourdomain.com/*` → FastAPI (`:8000`) for external backends (`/v1/chat/completions`, `/v1/project/me`, `/v1/catalog/status`, `/healthz`).
  - `https://hub.yourdomain.com/*` → Django Admin Dashboard (`:8080`, **MUST** be gated behind VPN, Tailscale, Cloudflare Access, or reverse-proxy SSO/Basic Auth).
- **Control Plane DB (PostgreSQL):** Stores `projects`, `project_api_keys` (HMAC hashes only), `project_table_permissions`, `project_ai_configs`, `project_user_policies`, `project_session_mappings`, `project_request_logs`, and `project_audit_logs`. Never creates tables inside customer operational databases.
- **Persistent Vault Volume:** Mount a durable encrypted volume at `/home/appuser/.rad` to preserve `SecretVault` (`secrets.enc`, `.vault_key`) and `connections.json`.

## 2. Required Production Environment Variables

```env
# API Service
UDB_ENVIRONMENT=prod
UDB_ALLOW_LOCAL_NO_AUTH=false
UDB_CONTROL_DB_URL=postgresql+psycopg://rad_ctrl:STRONG_PASSWORD@postgres:5432/rad_control
UDB_API_KEY_PEPPER=GENERATE_64_CHAR_RANDOM_SECRET
UDB_API_TOKENS={"GENERATE_STRONG_ADMIN_TOKEN":{"user_id":"owner","workspace_ids":["ws_default"],"roles":["admin"]}}
UDB_ALLOWED_HOSTS=api.yourdomain.com,rad-api,127.0.0.1
UDB_CORS_ORIGINS=
UDB_SQL_QUERY_TIMEOUT_SECONDS=15.0
UDB_PROJECT_DEFAULT_RPM=60
UDB_PROJECT_MAX_RESPONSE_BYTES=2000000
UDB_PROJECT_STREAM_MAX_SECONDS=120.0
UDB_PROJECT_REQUEST_RETENTION_DAYS=30

# Dashboard Service
UDB_DASHBOARD_DEBUG=0
UDB_DASHBOARD_SECRET_KEY=GENERATE_64_CHAR_RANDOM_SECRET
UDB_DASHBOARD_ALLOWED_HOSTS=hub.yourdomain.com,127.0.0.1
UDB_API_URL=http://rad-api:8000
UDB_API_TOKEN=MATCHING_ADMIN_TOKEN_FROM_UDB_API_TOKENS
```

> **Security Warning:** Never expose port `8080` directly to the public internet until a native multi-user Django login is configured. Put `hub.yourdomain.com` behind VPN/SSO/reverse-proxy authentication.

## 3. Running Migrations

Run control-plane Alembic migrations before starting production workers:

```bash
python -c "import os; from rad_sdb.storage.migrate import upgrade_control_db; upgrade_control_db(os.environ['UDB_CONTROL_DB_URL'])"
```

## 4. Reverse Proxy Notes (SSE Streaming)

### Caddy (streams SSE by default)
```caddyfile
api.yourdomain.com {
    reverse_proxy rad-api:8000 {
        flush_interval -1
    }
}
```

### Nginx (must disable buffering for SSE)
```nginx
location /v1/chat/completions {
    proxy_pass http://rad-api:8000;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 180s;
}
```

## 5. Current Production Caveats & Scaling Path

1. **API Workers:** `ProjectRateLimiter` and `ReplayNonceCache` are currently in-memory. Run **1 Uvicorn worker** initially (`--workers 1`), or replace them with Redis-backed storage before horizontal multi-replica scaling.
2. **Dashboard WSGI:** Run Django with Gunicorn (`gunicorn rad_sdb.apps.dashboard.wsgi:application --bind 0.0.0.0:8080 --workers 2`) and serve `/static/` via Nginx or WhiteNoise.
3. **Private Customer Databases:** Databases behind office firewalls require WireGuard/VPN/private VPC today with a dedicated read-only SQL user. For zero-inbound-port onboarding, plan a follow-up outbound **Connector Agent (Model B)**.
4. **Backups & Retention:** Schedule nightly encrypted `pg_dump` backups of `rad_control` + `~/.rad` vault backup, and prune old `project_request_logs` daily using `ProjectLogRepository.prune_older_than(days)`.
5. **Monitoring:** Probe `GET /healthz`, track `X-Request-Id` correlation headers, and monitor `401`/`403`/`429`/`503` rates from `project_request_logs`.
