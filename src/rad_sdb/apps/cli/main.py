"""Developer CLI (`rad`) — single-port server launcher + full API client commands."""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from rad_sdb.core.paths import ensure_rad_home
from rad_sdb.sdk.client import UDBClient

__version__ = "0.1.4"
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::"})  # nosec B104 - comparison only, default bind is 127.0.0.1
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})

app = typer.Typer(help="RAD-SDB — Universal Database Intelligence Platform", invoke_without_command=True)
source_app = typer.Typer(help="Manage data sources")
scan_app = typer.Typer(help="Trigger and inspect metadata scans")
snapshot_app = typer.Typer(help="Inspect, diff, and roll back snapshots")
model_app = typer.Typer(help="Import Reference Models and run candidate matching")
review_app = typer.Typer(help="Inspect and decide semantic mapping candidates")
mcp_app = typer.Typer(help="Run and inspect the RAD-SDB MCP server")

app.add_typer(source_app, name="source")
app.add_typer(scan_app, name="scan")
app.add_typer(snapshot_app, name="snapshot")
app.add_typer(model_app, name="model")
app.add_typer(review_app, name="review")
app.add_typer(mcp_app, name="mcp")

console = Console()


def _configure_console_encoding() -> None:
    """Prevent UnicodeEncodeError on legacy Windows cp1252 terminals."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            with _suppress_all():
                reconf(encoding="utf-8", errors="replace")


def _is_port_free(host: str, port: int) -> bool:
    bind_host = "127.0.0.1" if host in ("", "localhost") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((bind_host, port))
            return True
        except OSError:
            return False


def _choose_port(host: str, requested_port: int, *, auto_fallback: bool) -> int:
    if _is_port_free(host, requested_port):
        return requested_port
    if not auto_fallback:
        console.print(
            f"[red]ERROR:[/red] Port {requested_port} is already in use on {host}. "
            f"Run with [bold]rad --port {requested_port + 1}[/bold] or stop the other process."
        )
        raise typer.Exit(1)
    for candidate in range(requested_port + 1, requested_port + 21):
        if _is_port_free(host, candidate):
            console.print(
                f"[yellow]NOTE:[/yellow] Port {requested_port} is busy; using free port {candidate} instead."
            )
            return candidate
    console.print(
        f"[red]ERROR:[/red] No free port found in range {requested_port}-{requested_port + 20}."
    )
    raise typer.Exit(1)


def _serve_single_port(*, host: str, port: int, no_browser: bool, port_explicit: bool = False) -> None:
    """Start FastAPI + MCP + Django Dashboard together on ONE local port."""
    _configure_console_encoding()
    port = _choose_port(host, port, auto_fallback=not port_explicit)
    import django
    import uvicorn
    from django.core.wsgi import get_wsgi_application
    from starlette.middleware.wsgi import WSGIMiddleware

    from rad_sdb.apps.api.main import create_app
    from rad_sdb.core.config import Settings

    rad_home = ensure_rad_home()
    env_path = rad_home / ".env"
    api_url = f"http://127.0.0.1:{port}" if host in (_WILDCARD_HOSTS | _LOOPBACK_HOSTS) else f"http://{host}:{port}"

    os.environ.setdefault("UDB_API_URL", api_url)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rad_sdb.apps.dashboard.settings")

    allowed_hosts = {h.strip() for h in os.environ.get("UDB_ALLOWED_HOSTS", "127.0.0.1,localhost,testserver").split(",") if h.strip()}
    if host not in _WILDCARD_HOSTS:
        allowed_hosts.add(host)

    eff_mode = os.environ.get("UDB_STORAGE_MODE", "in_db").strip().lower() or "in_db"
    cfg = Settings(
        storage_mode=eff_mode,
        connections_registry_path=str(rad_home / "connections.json"),
        ai_env_path=str(env_path),
        ai_config_path=str(rad_home / "ai_providers.json"),
        secret_files_dir=str(rad_home / "secrets"),
        metadata_db_url=os.environ.get("UDB_METADATA_DB_URL", f"sqlite:///{(rad_home / 'metadata.db').as_posix()}"),
        control_db_url=os.environ.get("UDB_CONTROL_DB_URL", f"sqlite:///{(rad_home / 'control.db').as_posix()}"),
        allowed_hosts=",".join(sorted(allowed_hosts)),
    )

    if cfg.environment.lower() == "prod" and not cfg.api_tokens.strip():
        console.print("[red]ERROR:[/red] Set UDB_API_TOKENS before running in production mode.")
        raise typer.Exit(1)

    if host in _WILDCARD_HOSTS and not cfg.api_tokens.strip():
        console.print(
            "[yellow]WARNING:[/yellow] Binding to a network interface without UDB_API_TOKENS is insecure. "
            "Set UDB_API_TOKENS to require Bearer login."
        )

    fastapi_app = create_app(cfg)

    django.setup()
    django_wsgi = WSGIMiddleware(get_wsgi_application())
    fastapi_app.state.dashboard_wsgi = django_wsgi
    # Mount Django UI at "/" LAST so /healthz, /api/v1/*, and /mcp/* stay handled by FastAPI
    fastapi_app.mount("/", django_wsgi)

    url = f"http://{'127.0.0.1' if host in _WILDCARD_HOSTS else host}:{port}/"
    console.print(f"\n[bold blue]RAD-SDB v{__version__}[/bold blue] running on [link={url}]{url}[/link]")
    console.print(f"  Storage  : {'connected database (_udb_* tables)' if cfg.storage_mode == 'in_db' else 'legacy separate (' + cfg.metadata_db_url + ')'}")
    console.print(f"  Data dir : {rad_home}")
    console.print(f"  API docs : {url}docs")
    console.print(f"  MCP HTTP : {url}mcp/")
    console.print("  Press Ctrl+C to stop.\n")

    if not no_browser:
        def _open() -> None:
            time.sleep(1.2)
            with _suppress_all():
                webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(fastapi_app, host=host, port=port, log_level=os.environ.get("UDB_LOG_LEVEL", "info").lower())


class _suppress_all:  # noqa: N801
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_: object) -> bool:
        return True


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"rad-sdb {__version__}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    port: int | None = typer.Option(None, "--port", "-p", help="Local server port (default: 8000, auto-picks free port if busy)"),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host (default: 127.0.0.1)"),
    no_browser: bool = typer.Option(False, "--no-browser", help="Do not auto-open the browser"),
    version: bool = typer.Option(
        False, "--version", "-V", callback=_version_callback, is_eager=True, help="Show version and exit"
    ),
) -> None:
    """Start the RAD-SDB local server (API + MCP + Web UI on one port) when called without subcommands."""
    if ctx.invoked_subcommand is None:
        _serve_single_port(
            host=host,
            port=port if port is not None else 8000,
            no_browser=no_browser,
            port_explicit=port is not None,
        )


@app.command("doctor")
def doctor() -> None:
    """Diagnose Python, installed extras, DB drivers, ~/.rad permissions, ports, and local AI."""
    _configure_console_encoding()
    from rad_sdb.core.vault import SecretVault

    tbl = Table(title=f"RAD-SDB v{__version__} Environment Doctor")
    for col in ("Check", "Status", "Details / Fix"):
        tbl.add_column(col)

    py_ok = sys.version_info >= (3, 11)
    tbl.add_row(
        "Python",
        "[green]OK[/green]" if py_ok else "[red]FAIL[/red]",
        f"{platform.python_version()} ({platform.system()} {platform.machine()})"
        + ("" if py_ok else " — install Python 3.11+"),
    )

    core_mods = ("fastapi", "uvicorn", "django", "sqlglot", "httpx", "sqlalchemy", "alembic", "pydantic", "cryptography")
    missing_core = [m for m in core_mods if importlib.util.find_spec(m) is None]
    tbl.add_row(
        "Core runtime",
        "[green]OK[/green]" if not missing_core else "[red]FAIL[/red]",
        "All core packages present" if not missing_core else f"Missing: {', '.join(missing_core)} (reinstall rad-sdb)",
    )

    optional_checks = [
        ("MySQL driver", "pymysql", 'pip install "rad-sdb[mysql]"'),
        ("PostgreSQL driver", "psycopg", 'pip install "rad-sdb[postgres]"'),
        ("SQL Server driver", "pyodbc", 'pip install "rad-sdb[mssql]" (+ Microsoft ODBC Driver 17/18)'),
        ("Snowflake driver", "snowflake.connector", 'pip install "rad-sdb[snowflake]"'),
        ("Databricks driver", "databricks.sql", 'pip install "rad-sdb[databricks]"'),
        ("MCP server SDK", "mcp", 'pip install "rad-sdb[mcp]"'),
        ("OS Keyring", "keyring", 'pip install "rad-sdb[keyring]" (optional; Fernet fallback active)'),
    ]
    for label, mod, hint in optional_checks:
        try:
            present = importlib.util.find_spec(mod) is not None
        except ModuleNotFoundError:
            present = False
        tbl.add_row(
            label,
            "[green]OK[/green]" if present else "[yellow]OPT[/yellow]",
            "Installed" if present else escape(f"Not installed — {hint}"),
        )

    try:
        rad_home = ensure_rad_home()
        probe = rad_home / ".write_check"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        vault = SecretVault(rad_home)
        tbl.add_row(
            "Data dir & vault",
            "[green]OK[/green]",
            f"{rad_home} (writable, vault={vault.backend_name})",
        )
    except Exception as exc:
        tbl.add_row("Data dir & vault", "[red]FAIL[/red]", str(exc))

    port_ok = _is_port_free("127.0.0.1", 8000)
    tbl.add_row(
        "Port 8000",
        "[green]FREE[/green]" if port_ok else "[yellow]BUSY[/yellow]",
        "Ready" if port_ok else "In use — `rad` will auto-select next free port (or pass --port)",
    )

    for label, url in (
        ("Ollama (local AI)", "http://127.0.0.1:11434/api/tags"),
        ("FreeLLMAPI (proxy)", "http://127.0.0.1:31415/v1/models"),
    ):
        reachable = False
        try:
            with socket.create_connection(("127.0.0.1", int(url.split(":")[2].split("/")[0])), timeout=0.35):
                reachable = True
        except OSError:
            pass
        tbl.add_row(
            label,
            "[green]UP[/green]" if reachable else "[dim]OFF[/dim]",
            url if reachable else "Not running (optional — configure any cloud API or Ollama in /ai/)",
        )

    console.print(tbl)


def _client(api_url: str | None, workspace: str | None, token: str | None) -> UDBClient:
    return UDBClient(
        base_url=api_url or os.environ.get("UDB_API_URL", "http://127.0.0.1:8000"),
        workspace_id=workspace or os.environ.get("UDB_WORKSPACE_ID"),
        token=token or os.environ.get("UDB_API_TOKEN"),
    )


def _dump(data: Any) -> None:
    console.print_json(json.dumps(data, default=str))


@source_app.command("add")
def source_add(
    name: str = typer.Option(...),
    provider: str = typer.Option(..., help="sqlite | mysql | postgres | mssql | snowflake | databricks"),
    database: str = typer.Option(..., help="DB name or SQLite file path"),
    host: str | None = typer.Option(None),
    port: int | None = typer.Option(None),
    username: str | None = typer.Option(None),
    secret_ref: str = typer.Option("none://", help="env://VAR | file://path | none://"),
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    with _client(api_url, workspace, token) as client:
        res = client.create_source(
            {
                "name": name,
                "provider": provider,
                "database_name": database,
                "host": host,
                "port": port,
                "username": username,
                "secret_ref_uri": secret_ref,
            }
        )
    _dump(res)


@source_app.command("list")
def source_list(
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    with _client(api_url, workspace, token) as client:
        rows = client.list_sources()
    tbl = Table(title="Data Sources")
    for col in ("ID", "Name", "Provider", "Database", "RO Verified", "Active Snapshot"):
        tbl.add_column(col)
    for r in rows:
        tbl.add_row(
            r["id"],
            r["name"],
            r["provider"],
            r["database_name"],
            "yes" if r["read_only_verified"] else "no",
            r.get("active_snapshot_id") or "-",
        )
    console.print(tbl)


@source_app.command("test")
def source_test(
    source_id: str,
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    with _client(api_url, workspace, token) as client:
        _dump(client.test_source(source_id))


@scan_app.command("run")
def scan_run(
    source_id: str,
    allow_empty: bool = typer.Option(False),
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    with _client(api_url, workspace, token) as client:
        _dump(client.trigger_scan(source_id, allow_empty_snapshot=allow_empty))


@snapshot_app.command("list")
def snapshot_list(
    source_id: str,
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    with _client(api_url, workspace, token) as client:
        _dump(client.list_snapshots(source_id))


@snapshot_app.command("diff")
def snapshot_diff(
    base_snapshot_id: str,
    target_snapshot_id: str,
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    with _client(api_url, workspace, token) as client:
        _dump(client.get_diff(base_snapshot_id, target_snapshot_id))


@snapshot_app.command("rollback")
def snapshot_rollback(
    source_id: str,
    snapshot_id: str,
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    with _client(api_url, workspace, token) as client:
        _dump(client.activate_snapshot(source_id, snapshot_id))


@model_app.command("import")
def model_import(
    path: Path,
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    fmt = "json" if path.suffix.lower() == ".json" else "yaml"
    content = path.read_text(encoding="utf-8")
    with _client(api_url, workspace, token) as client:
        _dump(client.import_reference_model(content, fmt=fmt))


@model_app.command("match")
def model_match(
    source_id: str,
    model_version_id: str,
    snapshot_id: str | None = typer.Option(None),
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    with _client(api_url, workspace, token) as client:
        _dump(client.run_matcher(source_id, model_version_id, snapshot_id=snapshot_id))


@review_app.command("list")
def review_list(
    status: str | None = typer.Option(None),
    source_id: str | None = typer.Option(None),
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    with _client(api_url, workspace, token) as client:
        rows = client.list_review_queue(source_id=source_id, status=status)
    tbl = Table(title="Semantic Review Queue")
    for col in ("ID", "Column", "Concept", "Confidence", "Status"):
        tbl.add_column(col)
    for r in rows:
        tbl.add_row(
            r["id"],
            f"{r['object_name']}.{r['column_name']}",
            r["concept_id"],
            f"{r['confidence']:.2f}",
            r["status"],
        )
    console.print(tbl)


@review_app.command("decide")
def review_decide(
    candidate_id: str,
    action: str = typer.Option(..., help="approve | reject | reassign"),
    reviewer: str = typer.Option("cli_user"),
    rationale: str = typer.Option(""),
    new_concept_id: str | None = typer.Option(None),
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    with _client(api_url, workspace, token) as client:
        _dump(
            client.review_mapping(
                candidate_id,
                action=action,
                reviewer=reviewer,
                rationale=rationale,
                new_concept_id=new_concept_id,
            )
        )


@mcp_app.command("tools")
def mcp_tools(
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    """List all read-only MCP tools exposed by RAD-SDB."""
    with _client(api_url, workspace, token) as client:
        info = client.get_mcp_info()
    tbl = Table(title=f"RAD-SDB MCP Tools ({info['http_url']})")
    for col in ("Tool", "Category", "Guard", "Description"):
        tbl.add_column(col)
    for t in info["tools"]:
        guard = "RO + AST" if t.get("ast_guarded") else "Read-Only"
        tbl.add_row(t["name"], t["category"], guard, t["description"][:80])
    console.print(tbl)


@mcp_app.command("serve")
def mcp_serve(
    transport: str = typer.Option("stdio", help="stdio | streamable-http | sse"),
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8090),
    api_url: str | None = typer.Option(None),
    workspace: str | None = typer.Option(None),
    token: str | None = typer.Option(None),
) -> None:
    """Start the standalone RAD-SDB MCP server for external projects and AI clients."""
    from rad_sdb.apps.mcp.__main__ import main as mcp_main

    argv = ["--transport", transport, "--host", host, "--port", str(port)]
    if api_url:
        argv.extend(["--api-url", api_url])
    if workspace:
        argv.extend(["--workspace-id", workspace])
    if token:
        argv.extend(["--token", token])
    mcp_main(argv)


@app.command("migrate-in-db")
def migrate_in_db(
    apply: bool = typer.Option(False, "--apply", help="Write migrated rows into connected DBs (default is dry-run)."),
    control_db_url: str | None = typer.Option(None, "--control-db", help="Path/URL to legacy control.db."),
    connections_path: Path | None = typer.Option(None, "--connections", help="Path to connections.json."),  # noqa: B008
    pg_schema: str = typer.Option("udb_meta", "--pg-schema", help="Dedicated schema for PostgreSQL/MSSQL."),
    allow_sidecar: bool = typer.Option(False, "--allow-sidecar", help="Allow sidecar catalogs for non-SQL sources."),
) -> None:
    """Safely copy legacy control.db chat history into each project's connected database (non-destructive)."""
    _configure_console_encoding()
    from rad_sdb.core.secrets import DefaultSecretResolver
    from rad_sdb.core.vault import SecretVault
    from rad_sdb.storage.connection_registry import ConnectionRegistry
    from rad_sdb.storage.control_db import ControlDatabase
    from rad_sdb.storage.legacy_migrate import migrate_control_chat_to_in_db

    rad_home = ensure_rad_home()
    eff_control = control_db_url or os.environ.get(
        "UDB_CONTROL_DB_URL", f"sqlite:///{(rad_home / 'control.db').as_posix()}"
    )
    eff_conn = connections_path or (rad_home / "connections.json")
    cdb = ControlDatabase(eff_control)
    vault = SecretVault(rad_home)
    resolver = DefaultSecretResolver(allowed_file_dir=str(rad_home / "secrets"), vault=vault)
    try:
        report = migrate_control_chat_to_in_db(
            control_db=cdb,
            connections=ConnectionRegistry(eff_conn),
            secret_resolver=resolver,
            pg_schema=pg_schema,
            dry_run=not apply,
            allow_sidecar_catalog=allow_sidecar,
        )
    finally:
        cdb.dispose()
    _dump(report.to_dict())
    if report.errors:
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
