# ADR 0001: Modular Monorepo With Optional Extras

- **Status:** Accepted
- **Date:** 2026-12-25

## Context
UDIP must support a lightweight metadata core that runs with zero dashboard, database driver, or LLM dependencies, while still shipping MySQL/PostgreSQL adapters, FastAPI, Django dashboard, CLI, SDK, and an optional SQLGlot-guarded agent.

## Decision
Use a single Python package (`rad-sdb`, source in `src/rad_sdb/`) with strict internal module boundaries (`core`, `connectors`, `metadata`, `reference_model`, `storage`, `intelligence`, optional `agent`, `sdk`, `apps`) and optional dependency extras in `pyproject.toml`. Enforce module import rules via an automated AST boundary test in CI.

## Consequences
- Core install (`pip install -e .`) pulls only `pydantic`, `pydantic-settings`, `sqlalchemy`, `alembic`, `pyyaml`, and `structlog`.
- Boundary violations fail `pytest` immediately instead of drifting over time.
