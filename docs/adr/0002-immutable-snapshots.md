# ADR 0002: Immutable Snapshots and Atomic Activation

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
A failed or partial scan must never wipe or corrupt the last known good catalog used by developers, dashboards, or downstream AI queries.

## Decision
1. Each scan writes into a **new immutable `Snapshot`** in status `STAGED`.
2. Canonical SHA-256 content hashes (`column_hash`, `table_hash`, `snapshot_hash`) detect structural changes deterministically.
3. Activation swaps `data_source.active_snapshot_id` inside a single DB transaction, marking the prior active snapshot `SUPERSEDED`.
4. Rollback atomically re-points `active_snapshot_id` to an older immutable snapshot.
5. Anomalous empty scans against a non-empty active catalog are rejected unless explicitly overridden.

## Consequences
- Failed scans leave the active catalog untouched.
- Every API query, diff, and future agent question is pinned to an explicit `snapshot_id`.
