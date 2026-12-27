# ADR 0004: Native Implementation Without External AI Frameworks

## Status
Accepted

## Context
RAD-SDB requires deterministic schema introspection, immutable versioned metadata snapshots, strict secret handling, SQLGlot AST read-only validation, and an offline-capable web UI without heavy third-party AI framework dependencies.

## Decision
Implement schema discovery, metadata catalog persistence, `SecretVault`, SQLGlot AST read-only validation, adaptive Ollama/cloud provider adapters, MCP server, and the Django dashboard **natively** inside `src/rad_sdb/` with minimal, auditable dependencies.

## Consequences
- Zero external AI framework lock-in or transitive bloat.
- Full control over SQL safety, secret redaction, SSRF protection, and snapshot pinning.
- Optional heavy drivers (`mysql`, `postgres`, `mssql`, `snowflake`, `databricks`, `keyring`) remain strictly opt-in extras.
