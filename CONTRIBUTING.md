# Contributing to RAD-SDB

Thank you for contributing! RAD-SDB is an MIT-licensed, security-first database intelligence platform.

## Setup

```bash
git clone https://github.com/Spidy0519/rad-sdb.git
cd rad-sdb
uv sync --extra api --extra cli --extra sdk --extra dashboard --extra agent --extra mcp --extra dev
```

## Quality Checks

Run all checks before opening a pull request:

```bash
uv run pytest -q
uv run ruff check src tests
uv run mypy src
```

Optional security scanners:

```bash
uvx pip-audit
uvx bandit -r src
gitleaks detect --source .
```

## Core Architecture Rules

1. Respect module dependency boundaries enforced by `tests/unit/test_architecture_boundaries.py`:
   - `core` imports nothing internal.
   - `connectors` imports only `core`.
   - `metadata` imports `core`, `connectors`.
   - `reference_model`, `storage`, `intelligence` import only allowed lower layers.
2. Never commit real credentials, `.env`, `.udb/`, or `.rad/`.
3. Never bypass `validate_read_only_sql()` or weaken read-only guarantees.
4. Keep UI icons and assets offline-friendly (no external CDN dependencies).
5. Always use synthetic/disposable SQLite databases in tests.
