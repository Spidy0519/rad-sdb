"""Application settings separating metadata catalog DB from source DBs."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables (prefix ``UDB_``)."""

    model_config = SettingsConfigDict(
        env_prefix="UDB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: str = Field(default="dev", description="dev | test | prod")
    log_level: str = Field(default="INFO")
    metadata_db_url: str = Field(
        default="sqlite:///./.udb/metadata.db",
        description="Legacy-only metadata DB URL (used ONLY when UDB_STORAGE_MODE=separate AND UDB_ALLOW_LEGACY_SEPARATE=true).",
    )
    storage_mode: str = Field(
        default="in_db",
        description="in_db (default & mandatory: stores metadata, chat history, follow-ups, and memory inside the connected database) | separate (legacy migration only; requires UDB_ALLOW_LEGACY_SEPARATE=true).",
    )
    allow_legacy_separate: bool = Field(
        default=False,
        description="Explicit opt-in required to run legacy UDB_STORAGE_MODE=separate during migration.",
    )
    allow_sidecar_catalog: bool = Field(
        default=False,
        description="Explicit opt-in allowing non-relational/cloud-warehouse sources (MongoDB, Snowflake, Databricks) to use a local sidecar SQLite catalog instead of failing loudly.",
    )
    connections_registry_path: str = Field(
        default=".udb/connections.json",
        description="Minimal pointer-only JSON registry (no catalog metadata, no passwords).",
    )
    metadata_table_prefix: str = Field(
        default="_udb_",
        description="Table prefix used for internal metadata tables in SQLite/MySQL.",
    )
    metadata_schema_pg: str = Field(
        default="udb_meta",
        description="Dedicated schema used for internal metadata tables in PostgreSQL.",
    )
    auto_detect_schema_drift: bool = Field(
        default=True,
        description="Check lightweight live schema fingerprint before AI/catalog requests.",
    )
    ai_max_context_tables: int = Field(default=8, ge=1, le=50)
    ai_max_context_chars: int = Field(default=4500, ge=500, le=30000)
    api_tokens: str = Field(
        default="",
        description="Optional JSON map of bearer token -> principal definition.",
    )
    allow_local_no_auth: bool = Field(
        default=True,
        description="Allow tokenless local dev/test access when UDB_API_TOKENS is empty and environment != 'prod'.",
    )
    allow_private_ai_urls: bool = Field(
        default=False,
        description="Allow AI provider base URLs pointing at private/RFC1918 LAN addresses (metadata IPs are always blocked).",
    )
    api_rate_limit_per_minute: int = Field(
        default=240,
        ge=10,
        le=10000,
        description="Per-client in-memory rate limit (requests/minute) for API and MCP endpoints.",
    )
    sql_query_timeout_seconds: float = Field(
        default=15.0,
        ge=1.0,
        le=120.0,
        description="Maximum execution time (seconds) for read-only SQL queries.",
    )
    disable_row_sharing: bool = Field(
        default=False,
        description="Hard server-side switch preventing ANY raw sample rows from being sent to AI providers.",
    )
    mask_pii_for_ai: bool = Field(
        default=True,
        description="Mask sensitive columns and PII patterns (email/phone/SSN/cards/tokens) before sending sample rows to AI.",
    )
    allowed_hosts: str = Field(
        default="127.0.0.1,localhost,testserver",
        description="Comma-separated allowed Host headers for TrustedHostMiddleware.",
    )
    cors_origins: str = Field(
        default="",
        description="Optional comma-separated allowed CORS origins (empty = same-origin only).",
    )
    prefer_os_keyring: bool = Field(
        default=True,
        description="Store encrypted secrets in OS keyring when available, else Fernet file under ~/.rad.",
    )
    default_workspace_id: str = Field(default="ws_default")
    default_workspace_name: str = Field(default="Default Workspace")
    scan_batch_size: int = Field(default=50, ge=1, le=500)
    allow_empty_snapshot_override: bool = Field(default=False)
    secret_files_dir: str = Field(
        default=".udb/secrets",
        description="Base directory allowed for file:// secret references.",
    )
    ai_env_path: str | None = Field(
        default=".env",
        description="Local gitignored .env file where connected AI API keys are persisted.",
    )
    ai_config_path: str | None = Field(
        default=".udb/ai_providers.json",
        description="Non-secret JSON file persisting connected AI providers, order, and failover.",
    )
    # Multi-project external integration control plane settings
    control_db_url: str = Field(
        default="sqlite:///./.udb/control.db",
        description="Central control plane DB URL for projects, API key hashes, policies, and audit logs (never writes into customer DBs).",
    )
    api_key_pepper: str = Field(
        default="",
        description="Optional server-side HMAC pepper for project API key hashes (auto-generated in SecretVault if unset).",
    )
    project_default_rpm: int = Field(
        default=60,
        ge=1,
        le=10000,
        description="Default per-project/per-key rate limit (requests/minute) for /v1 runtime routes.",
    )
    project_max_response_bytes: int = Field(
        default=2_000_000,
        ge=10_000,
        le=50_000_000,
        description="Maximum serialized JSON response size (bytes) for /v1/chat/completions.",
    )
    project_stream_max_seconds: float = Field(
        default=120.0,
        ge=5.0,
        le=600.0,
        description="Maximum duration (seconds) for SSE streams on /v1/chat/completions.",
    )
    project_request_retention_days: int = Field(
        default=30,
        ge=1,
        le=3650,
        description="Retention window (days) for project_request_logs rows.",
    )
    chat_retention_days: int = Field(
        default=0,
        ge=0,
        le=3650,
        description="Default retention window (days) for persisted external chat sessions (0 = retain forever).",
    )
    persist_chat_sample_rows: bool = Field(
        default=True,
        description="Store bounded sample rows in persisted chat turn metadata (set false for stricter data minimization).",
    )
    # Opt-in native Ollama /api/chat performance path (applies ONLY when provider == 'ollama')
    ollama_optimize_enabled: bool = Field(
        default=True,
        description="Enable native Ollama /api/chat optimizations (adaptive hardware, structured schema, reused HTTP client).",
    )
    ollama_adaptive_hardware: bool = Field(
        default=True,
        description="Auto-detect OS, CPU cores, RAM, GPU VRAM, and installed Ollama models to adapt execution dynamically.",
    )
    ollama_keep_alive: str = Field(
        default="30m",
        description="Ollama keep_alive duration to keep the model warm in memory (e.g. 30m, 1h).",
    )
    ollama_num_ctx: int = Field(
        default=4096,
        ge=1024,
        le=131072,
        description="Fixed context window size for Ollama calls (4096 keeps CPU/RAM fast and avoids reloads).",
    )
    ollama_num_predict_sql: int = Field(
        default=160,
        ge=64,
        le=2048,
        description="Max output tokens for Ollama SQL generation calls (tight cap prevents runaway CPU eval).",
    )
    ollama_num_predict_summary: int = Field(
        default=160,
        ge=64,
        le=2048,
        description="Max output tokens for Ollama summary calls.",
    )
    ollama_max_context_tables: int = Field(
        default=4,
        ge=1,
        le=20,
        description="Maximum relevant tables sent in Ollama compact schema prompt.",
    )
    ollama_max_context_chars: int = Field(
        default=1600,
        ge=500,
        le=12000,
        description="Maximum schema DDL characters sent to Ollama to keep prompt_eval fast.",
    )
    ollama_connect_timeout: float = Field(
        default=5.0,
        ge=1.0,
        le=60.0,
        description="TCP connect timeout (seconds) for Ollama HTTP client.",
    )
    ollama_read_timeout: float = Field(
        default=60.0,
        ge=5.0,
        le=300.0,
        description="Read timeout (seconds) for Ollama HTTP client (CPU models need headroom; dead servers fail in connect_timeout=5s).",
    )
    drift_check_ttl_seconds: float = Field(
        default=30.0,
        ge=0.0,
        le=3600.0,
        description="Cache live DDL fingerprint checks per source for N seconds to skip repeated INFORMATION_SCHEMA queries.",
    )
    ollama_disable_thinking: bool = Field(
        default=True,
        description="Send think=false to Ollama models that support disabling reasoning traces.",
    )
    ollama_max_sql_retries: int = Field(
        default=1,
        ge=0,
        le=1,
        description="Maximum SQL self-correction retries for syntax/unknown-column errors (never security rejections).",
    )
    ollama_history_turns: int = Field(
        default=4,
        ge=1,
        le=10,
        description="Number of recent (Q, SQL) follow-up turns sent to Ollama (no result rows).",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings."""
    return Settings()
