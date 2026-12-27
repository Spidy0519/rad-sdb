"""Server-rendered Django views delegating all data access to FastAPI via UDBClient."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote_plus

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render

from rad_sdb.sdk.client import UDBAPIError, UDBClient


def _client() -> UDBClient:
    return UDBClient(
        base_url=settings.UDB_API_URL,
        token=settings.UDB_API_TOKEN,
        workspace_id=settings.UDB_WORKSPACE_ID,
    )


def _redirect_with_msg(path: str, msg: str) -> HttpResponse:
    return redirect(f"{path}?msg={quote_plus(msg)}")


def _shell_context(
    client: UDBClient,
    *,
    active_nav: str,
    breadcrumb: str,
    active_source_id: str | None = None,
    active_snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Shared sidebar & top-toolbar state for the Motion-style application shell."""
    sources = client.list_sources()
    providers = client.list_providers()
    pending = client.list_review_queue(status="needs_review")
    active_source = None
    if active_source_id:
        active_source = next((s for s in sources if s["id"] == active_source_id), None)
    if active_source is None and sources:
        active_source = sources[0]
    snap_id = active_snapshot_id or (active_source.get("active_snapshot_id") if active_source else None)
    try:
        ai_state = client.get_ai_config()
    except Exception:
        ai_state = {"config": {"provider": "builtin", "model": "udb-deterministic-v1"}, "has_api_key": False}
    return {
        "nav_sources": sources,
        "nav_providers": providers,
        "nav_active_source": active_source,
        "nav_active_snapshot_id": snap_id,
        "nav_pending_count": len(pending),
        "nav_ai": ai_state,
        "nav_active": active_nav,
        "breadcrumb": breadcrumb,
        "api_url": settings.UDB_API_URL,
    }


def _render_error(request: HttpRequest, exc: Exception) -> HttpResponse:
    return render(
        request,
        "dashboard/error.html",
        {
            "error_message": str(exc),
            "nav_active": "",
            "breadcrumb": "Error",
            "nav_providers": ["sqlite", "mysql", "postgres"],
            "nav_sources": [],
            "nav_active_source": None,
            "nav_active_snapshot_id": None,
            "nav_pending_count": 0,
        },
        status=502,
    )


def home(request: HttpRequest) -> HttpResponse:
    try:
        with _client() as c:
            ctx = _shell_context(c, active_nav="databases", breadcrumb="Databases")
            ctx["sources"] = ctx["nav_sources"]
            ctx["providers"] = ctx["nav_providers"]
            ctx["initial_tab"] = request.GET.get("tab", "store")
            ctx["msg"] = request.GET.get("msg")
        return render(request, "dashboard/home.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def connections_wizard(request: HttpRequest) -> HttpResponse:
    """Dedicated 2-step Database Connection wizard matching the AI-API Swap UI."""
    try:
        with _client() as c:
            ctx = _shell_context(c, active_nav="databases", breadcrumb="Database Connections")
            ctx["sources"] = ctx["nav_sources"]
            ctx["providers"] = ctx["nav_providers"]
            ctx["initial_tab"] = "connection"
            ctx["msg"] = request.GET.get("msg")
        return render(request, "dashboard/home.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def source_create(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return redirect("home")
    try:
        provider = request.POST["provider"].strip()
        extra_options: dict[str, Any] = {}
        if provider == "snowflake":
            for k in ("account", "warehouse", "role", "auth_mode", "private_key_path"):
                v = request.POST.get(k, "").strip()
                if v:
                    extra_options[k] = v
        elif provider == "databricks":
            for k in ("http_path", "catalog", "auth_mode"):
                v = request.POST.get(k, "").strip()
                if v:
                    extra_options[k] = v
        elif provider == "mssql":
            odbc = request.POST.get("odbc_driver", "").strip()
            if odbc:
                extra_options["odbc_driver"] = odbc

        payload: dict[str, Any] = {
            "name": request.POST["name"].strip(),
            "provider": provider,
            "database_name": request.POST["database_name"].strip(),
            "host": request.POST.get("host", "").strip() or None,
            "port": int(request.POST["port"]) if request.POST.get("port", "").strip() else None,
            "username": request.POST.get("username", "").strip() or None,
            "secret_ref_uri": request.POST.get("secret_ref_uri", "none://").strip() or "none://",
            "extra_options": extra_options,
        }
        with _client() as c:
            src = c.create_source(payload)
        return redirect("source_detail", source_id=src["id"])
    except (UDBAPIError, KeyError, ValueError) as exc:
        return _render_error(request, exc)


def source_delete(request: HttpRequest, source_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("home")
    try:
        with _client() as c:
            c.delete_source(source_id)
        return _redirect_with_msg("/", "Connection deleted.")
    except Exception as exc:
        return _render_error(request, exc)


def source_detail(request: HttpRequest, source_id: str) -> HttpResponse:
    try:
        with _client() as c:
            source = c.get_source(source_id)
            scans = c.list_scans(source_id)
            snapshots = c.list_snapshots(source_id)
            models = c.list_reference_models()
            context_packet = None
            if source.get("active_snapshot_id"):
                context_packet = c.get_context(source["active_snapshot_id"])
            ctx = _shell_context(
                c,
                active_nav="source",
                breadcrumb=f"{source['name'].upper()} / Overview",
                active_source_id=source_id,
                active_snapshot_id=source.get("active_snapshot_id"),
            )
            ctx.update(
                {
                    "source": source,
                    "scans": scans,
                    "snapshots": snapshots,
                    "models": models,
                    "context_packet": context_packet,
                    "context_json": json.dumps(context_packet, indent=2) if context_packet else "",
                    "msg": request.GET.get("msg"),
                }
            )
        return render(request, "dashboard/source_detail.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def source_test(request: HttpRequest, source_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("source_detail", source_id=source_id)
    try:
        with _client() as c:
            res = c.test_source(source_id)
        return _redirect_with_msg(
            f"/sources/{source_id}/",
            str(res.get("message", "Test complete")),
        )
    except Exception as exc:
        return _render_error(request, exc)


def source_scan(request: HttpRequest, source_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("source_detail", source_id=source_id)
    try:
        with _client() as c:
            res = c.trigger_scan(source_id)
        status = res["scan_run"]["status"]
        err = res["scan_run"].get("error_message")
        msg = f"Scan {status}: {err}" if err else f"Scan {status}"
        return _redirect_with_msg(f"/sources/{source_id}/", msg)
    except Exception as exc:
        return _render_error(request, exc)


def snapshot_activate(request: HttpRequest, source_id: str, snapshot_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("source_detail", source_id=source_id)
    try:
        with _client() as c:
            c.activate_snapshot(source_id, snapshot_id)
        return _redirect_with_msg(f"/sources/{source_id}/", f"Activated snapshot {snapshot_id}")
    except Exception as exc:
        return _render_error(request, exc)


def _find_owner_source(client: UDBClient, snapshot_id: str) -> dict[str, Any] | None:
    """Resolve the exact database source owning ``snapshot_id``."""
    all_sources = client.list_sources()
    owner = next(
        (s for s in all_sources if s.get("active_snapshot_id") == snapshot_id),
        None,
    )
    if owner is not None:
        return owner
    for s in all_sources:
        try:
            snaps = client.list_snapshots(s["id"])
        except Exception:
            continue
        if any(sn.get("id") == snapshot_id for sn in snaps):
            return s
    return None


def catalog_view(request: HttpRequest, snapshot_id: str) -> HttpResponse:
    """Three-column DB Explorer (Tables list | Schema/Constraints/Indexes | Semantics Inspector)."""
    query = request.GET.get("q", "").strip()
    selected_table = request.GET.get("table", "").strip()
    try:
        with _client() as c:
            objs = c.list_objects(snapshot_id, search=query or None, limit=250)
            mappings = c.list_review_queue(snapshot_id=snapshot_id)
            graph = c.get_graph(snapshot_id)
            owner_source = _find_owner_source(c, snapshot_id)
            crumb = (
                f"{owner_source['name'].upper()} / DB Explorer"
                if owner_source
                else "DB Explorer"
            )
            ctx = _shell_context(
                c,
                active_nav="explorer",
                breadcrumb=crumb,
                active_source_id=owner_source["id"] if owner_source else None,
                active_snapshot_id=snapshot_id,
            )
        all_items = objs["items"]
        mappings_by_col: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for m in mappings:
            key = (m["schema_name"], m["object_name"], m["column_name"])
            mappings_by_col.setdefault(key, []).append(m)

        selected_obj = None
        if selected_table:
            selected_obj = next((o for o in all_items if o["name"] == selected_table), None)
        if selected_obj is None and all_items:
            selected_obj = all_items[0]

        selected_mappings: list[dict[str, Any]] = []
        selected_edges: list[dict[str, Any]] = []
        if selected_obj is not None:
            for col in selected_obj["columns"]:
                col_maps = mappings_by_col.get(
                    (selected_obj["schema_name"], selected_obj["name"], col["name"]), []
                )
                approved = next((m for m in col_maps if m["status"] == "approved"), None)
                col["approved_concept"] = approved["concept_name"] if approved else None
                col["approved_concept_id"] = approved["concept_id"] if approved else None
                col["mapping_status"] = col_maps[0]["status"] if col_maps else None
                selected_mappings.extend(col_maps)
            qname = f"{selected_obj['schema_name']}.{selected_obj['name']}"
            selected_edges = [
                e for e in graph.get("edges", []) if e["from_node"] == qname or e["to_node"] == qname
            ]

        ctx.update(
            {
                "snapshot_id": snapshot_id,
                "source": owner_source,
                "objects": all_items,
                "selected_obj": selected_obj,
                "selected_mappings": selected_mappings,
                "selected_edges": selected_edges,
                "total": objs["total"],
                "query": query,
            }
        )
        return render(request, "dashboard/catalog.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def diff_view(request: HttpRequest, source_id: str) -> HttpResponse:
    base_id = request.GET.get("base", "")
    target_id = request.GET.get("target", "")
    try:
        with _client() as c:
            source = c.get_source(source_id)
            snapshots = c.list_snapshots(source_id)
            diff_data = None
            if base_id and target_id:
                diff_data = c.get_diff(base_id, target_id)
            elif len(snapshots) >= 2:
                base_id = snapshots[1]["id"]
                target_id = snapshots[0]["id"]
                diff_data = c.get_diff(base_id, target_id)
            ctx = _shell_context(
                c,
                active_nav="diff",
                breadcrumb=f"{source['name'].upper()} / Schema Diff",
                active_source_id=source_id,
                active_snapshot_id=source.get("active_snapshot_id"),
            )
        ctx.update(
            {
                "source": source,
                "source_id": source_id,
                "snapshots": snapshots,
                "base_id": base_id,
                "target_id": target_id,
                "diff": diff_data,
            }
        )
        return render(request, "dashboard/diff.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def graph_view(request: HttpRequest, snapshot_id: str) -> HttpResponse:
    try:
        with _client() as c:
            graph = c.get_graph(snapshot_id)
            owner_source = _find_owner_source(c, snapshot_id)
            crumb = (
                f"{owner_source['name'].upper()} / FK Graph"
                if owner_source
                else "FK Relationship Graph"
            )
            ctx = _shell_context(
                c,
                active_nav="graph",
                breadcrumb=crumb,
                active_source_id=owner_source["id"] if owner_source else None,
                active_snapshot_id=snapshot_id,
            )
        enriched_edges = [
            {
                **e,
                "from_table": str(e.get("from_node", "")).split(".")[-1],
                "to_table": str(e.get("to_node", "")).split(".")[-1],
            }
            for e in graph.get("edges", [])
        ]
        ctx.update(
            {
                "snapshot_id": snapshot_id,
                "source": owner_source,
                "graph": {**graph, "edges": enriched_edges},
                "graph_data": graph,
                "graph_json": json.dumps(graph),
            }
        )
        return render(request, "dashboard/graph.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def models_view(request: HttpRequest) -> HttpResponse:
    try:
        with _client() as c:
            if request.method == "POST":
                content = request.POST.get("content", "")
                fmt = request.POST.get("format", "yaml")
                c.import_reference_model(content, fmt=fmt)
                return _redirect_with_msg("/models/", "Reference model imported.")
            models = c.list_reference_models()
            ctx = _shell_context(c, active_nav="models", breadcrumb="Reference Models")
        ctx.update({"models": models, "msg": request.GET.get("msg")})
        return render(request, "dashboard/models.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def run_match(request: HttpRequest, source_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("source_detail", source_id=source_id)
    try:
        model_version_id = request.POST["model_version_id"]
        with _client() as c:
            c.run_matcher(source_id, model_version_id)
        return redirect(f"/review/?source_id={source_id}")
    except Exception as exc:
        return _render_error(request, exc)


def review_view(request: HttpRequest) -> HttpResponse:
    source_id = request.GET.get("source_id") or None
    status_filter = request.GET.get("status") or None
    try:
        with _client() as c:
            items = c.list_review_queue(source_id=source_id, status=status_filter)
            all_items = c.list_review_queue(source_id=source_id)
            counts = {
                "all": len(all_items),
                "needs_review": sum(1 for i in all_items if i["status"] == "needs_review"),
                "approved": sum(1 for i in all_items if i["status"] == "approved"),
                "rejected": sum(1 for i in all_items if i["status"] == "rejected"),
                "stale": sum(1 for i in all_items if i["status"] == "stale"),
            }
            ctx = _shell_context(
                c,
                active_nav="review",
                breadcrumb="Semantic Review Queue",
                active_source_id=source_id,
            )
        ctx.update(
            {
                "items": items,
                "counts": counts,
                "source_id": source_id or "",
                "status_filter": status_filter or "",
            }
        )
        return render(request, "dashboard/review.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def review_decide(request: HttpRequest, candidate_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("review_view")
    try:
        with _client() as c:
            c.review_mapping(
                candidate_id,
                action=request.POST["action"],
                reviewer=request.POST.get("reviewer", "dashboard_user"),
                rationale=request.POST.get("rationale", ""),
            )
        return redirect(request.META.get("HTTP_REFERER") or "review_view")
    except Exception as exc:
        return _render_error(request, exc)


def overview_view(request: HttpRequest) -> HttpResponse:
    """Monitoring Overview with compact metric cards and inline SVG bar/donut charts."""
    try:
        with _client() as c:
            ov = c.get_overview()
            ctx = _shell_context(c, active_nav="overview", breadcrumb="Monitoring / Overview")
        ctx.update(
            {
                "ov": ov,
                "table_sizes_data": ov["table_sizes"],
                "mapping_counts_data": ov["mapping_counts"],
                "table_sizes_json": json.dumps(ov["table_sizes"]),
                "mapping_counts_json": json.dumps(ov["mapping_counts"]),
            }
        )
        return render(request, "dashboard/overview.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def runs_view(request: HttpRequest) -> HttpResponse:
    """Trace-style compact monitoring cards for scan runs."""
    try:
        with _client() as c:
            ov = c.get_overview()
            ctx = _shell_context(c, active_nav="runs", breadcrumb="Monitoring / Scan Runs")
        ctx.update({"runs": ov["recent_runs"]})
        return render(request, "dashboard/runs.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def chat_view(request: HttpRequest) -> HttpResponse:
    """Motion-style read-only AI Chat UI pinned to a snapshot and approved mappings."""
    source_id = request.GET.get("source_id") or None
    try:
        with _client() as c:
            ctx = _shell_context(
                c,
                active_nav="chat",
                breadcrumb="AI Chat (Read-Only)",
                active_source_id=source_id,
            )
            models = c.list_reference_models()
            snapshots = (
                c.list_snapshots(ctx["nav_active_source"]["id"])
                if ctx["nav_active_source"]
                else []
            )
        ctx.update({"models": models, "snapshots": snapshots})
        return render(request, "dashboard/chat.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def chat_ask_api(request: HttpRequest) -> JsonResponse:
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
        source_id = str(body.get("source_id", "")).strip()
        question = str(body.get("question", "")).strip()
        if not source_id or not question:
            return JsonResponse({"error": "source_id and question are required."}, status=400)
        with _client() as c:
            ans = c.ask_source(
                source_id,
                question,
                snapshot_id=body.get("snapshot_id") or None,
                model_version_id=body.get("model_version_id") or None,
                ai_summarize=bool(body.get("ai_summarize", False)),
                session_id=str(body.get("session_id") or "default").strip() or "default",
                max_rows=int(body["max_rows"]) if body.get("max_rows") else None,
                max_context_tables=int(body["max_context_tables"]) if body.get("max_context_tables") else None,
            )
        return JsonResponse(ans)
    except UDBAPIError as exc:
        return JsonResponse({"error": exc.message, "code": exc.code}, status=exc.status_code)
    except Exception as exc:
        return JsonResponse({"error": str(exc)}, status=502)


def chat_snapshots_api(request: HttpRequest) -> JsonResponse:
    """Return snapshots strictly for the selected source_id (prevents cross-DB snapshot reuse)."""
    source_id = request.GET.get("source_id", "").strip()
    if not source_id:
        return JsonResponse({"snapshots": []})
    try:
        with _client() as c:
            snaps = c.list_snapshots(source_id)
        return JsonResponse({"source_id": source_id, "snapshots": snaps})
    except UDBAPIError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status_code)
    except Exception as exc:
        return JsonResponse({"error": str(exc)}, status=502)


def chat_memory_api(request: HttpRequest) -> JsonResponse:
    source_id = request.GET.get("source_id", "").strip()
    session_id = request.GET.get("session_id", "default").strip() or "default"
    if not source_id:
        return JsonResponse({"turn_count": 0, "turns": []})
    try:
        with _client() as c:
            return JsonResponse(c.get_source_memory(source_id, session_id=session_id))
    except Exception as exc:
        return JsonResponse({"turn_count": 0, "turns": [], "error": str(exc)}, status=502)


def chat_memory_clear_api(request: HttpRequest) -> JsonResponse:
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
        source_id = str(body.get("source_id", "")).strip()
        session_id = str(body.get("session_id") or "").strip() or None
        if not source_id:
            return JsonResponse({"error": "source_id required"}, status=400)
        with _client() as c:
            return JsonResponse(c.clear_source_memory(source_id, session_id=session_id))
    except Exception as exc:
        return JsonResponse({"error": str(exc)}, status=502)


def chat_threads_api(request: HttpRequest) -> JsonResponse:
    """List or create persistent chat threads stored inside the active source DB."""
    if request.method == "GET":
        source_id = request.GET.get("source_id", "").strip()
        if not source_id:
            return JsonResponse({"threads": []})
        try:
            with _client() as c:
                return JsonResponse({"source_id": source_id, "threads": c.list_chats(source_id)})
        except Exception as exc:
            return JsonResponse({"threads": [], "error": str(exc)}, status=502)
    if request.method == "POST":
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
            source_id = str(body.get("source_id", "")).strip()
            title = str(body.get("title") or "New Chat").strip() or "New Chat"
            if not source_id:
                return JsonResponse({"error": "source_id required"}, status=400)
            with _client() as c:
                return JsonResponse(c.create_chat(source_id, title=title), status=201)
        except Exception as exc:
            return JsonResponse({"error": str(exc)}, status=502)
    return JsonResponse({"error": "Method not allowed"}, status=405)


def chat_thread_detail_api(request: HttpRequest, session_id: str) -> JsonResponse:
    """Load, rename, or delete a single persistent chat thread."""
    if request.method == "GET":
        source_id = request.GET.get("source_id", "").strip()
        if not source_id:
            return JsonResponse({"error": "source_id required"}, status=400)
        try:
            with _client() as c:
                return JsonResponse(c.get_chat(source_id, session_id))
        except Exception as exc:
            return JsonResponse({"error": str(exc)}, status=502)
    if request.method == "POST":
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
            source_id = str(body.get("source_id", "")).strip()
            action = str(body.get("action", "")).strip()
            if not source_id:
                return JsonResponse({"error": "source_id required"}, status=400)
            with _client() as c:
                if action == "rename":
                    title = str(body.get("title", "")).strip()
                    return JsonResponse(c.rename_chat(source_id, session_id, title))
                if action == "delete":
                    return JsonResponse(c.delete_chat(source_id, session_id))
            return JsonResponse({"error": "Invalid action"}, status=400)
        except Exception as exc:
            return JsonResponse({"error": str(exc)}, status=502)
    return JsonResponse({"error": "Method not allowed"}, status=405)


def ai_providers_view(request: HttpRequest) -> HttpResponse:
    """Hot-Swap AI API configuration tab (zero restart, no plaintext key persisted)."""
    try:
        with _client() as c:
            ctx = _shell_context(c, active_nav="ai", breadcrumb="AI Providers (Hot-Swap)")
            ai_state = ctx["nav_ai"]
        connected_apis = ai_state.get("connections") or [
            entry
            for entry in ai_state.get("store", [])
            if entry.get("has_key") or entry.get("is_active")
        ]
        ctx.update(
            {
                "ai_state": ai_state,
                "connected_apis": connected_apis,
                "presets_data": ai_state.get("presets", []),
                "freellmapi_status_data": ai_state.get("freellmapi_status", {}),
                "presets_json": json.dumps(ai_state.get("presets", [])),
                "freellmapi_status_json": json.dumps(ai_state.get("freellmapi_status", {})),
                "msg": request.GET.get("msg"),
                "msg_kind": request.GET.get("kind", "info"),
            }
        )
        return render(request, "dashboard/ai_providers.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def ai_providers_update(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return redirect("ai_providers_view")
    try:
        payload: dict[str, Any] = {
            "provider": request.POST.get("provider", "builtin").strip(),
            "model": request.POST.get("model", "").strip() or None,
            "base_url": request.POST.get("base_url", "").strip(),
            "secret_ref_uri": request.POST.get("secret_ref_uri", "none://").strip() or "none://",
            "runtime_api_key": request.POST.get("runtime_api_key", "").strip() or None,
            "clear_runtime_key": request.POST.get("clear_runtime_key") == "1",
            "temperature": float(request.POST.get("temperature", "0.0") or 0.0),
            "max_rows": int(request.POST.get("max_rows", "200") or 200),
        }
        with _client() as c:
            state = c.update_ai_config(payload)
            cfg = state["config"]
            if request.POST.get("test_after_save") == "1":
                res = c.test_ai_provider()
                kind = "ok" if res.get("ok") else "err"
                return redirect(f"/ai/?msg={quote_plus(str(res.get('message', '')))}&kind={kind}")
        if cfg["provider"] not in ("builtin", "ollama", "custom") and not state.get("has_api_key"):
            return redirect(
                f"/ai/?msg={quote_plus('Saved provider ' + cfg['provider'] + ', but NO API key is active yet. Paste a key or set the env var.')}&kind=err"
            )
        preview = state.get("key_preview") or "no key required"
        summary = f"Hot-swapped to {cfg['provider']} ({cfg['model']}) · {preview}."
        return redirect(f"/ai/?msg={quote_plus(summary)}&kind=ok")
    except Exception as exc:
        return _render_error(request, exc)


def ai_providers_test(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return redirect("ai_providers_view")
    try:
        with _client() as c:
            res = c.test_ai_provider()
        kind = "ok" if res.get("ok") else "err"
        return redirect(f"/ai/?msg={quote_plus(str(res.get('message', '')))}&kind={kind}")
    except Exception as exc:
        return _render_error(request, exc)


def ai_failover_update(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return redirect("ai_providers_view")
    try:
        payload: dict[str, Any] = {}
        if "auto_failover" in request.POST:
            payload["auto_failover"] = request.POST["auto_failover"] == "1"
        if request.POST.get("provider"):
            payload["provider"] = request.POST["provider"].strip()
        if request.POST.get("direction"):
            payload["direction"] = request.POST["direction"].strip()
        if "enabled" in request.POST:
            payload["enabled"] = request.POST["enabled"] == "1"
        with _client() as c:
            c.update_ai_failover(payload)
        return redirect("/ai/?msg=Updated+failover+settings.&kind=ok")
    except Exception as exc:
        return _render_error(request, exc)


def ai_connection_delete(request: HttpRequest, provider: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("ai_providers_view")
    try:
        remove_key = request.POST.get("remove_key") == "1"
        with _client() as c:
            c.delete_ai_connection(provider, remove_key=remove_key)
        note = f"Removed {provider}" + (" and deleted key from .env." if remove_key else ".")
        return redirect(f"/ai/?msg={quote_plus(note)}&kind=ok")
    except Exception as exc:
        return _render_error(request, exc)


def ai_models_api(request: HttpRequest) -> JsonResponse:
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
        with _client() as c:
            res = c.list_ai_models(
                {
                    "provider": str(body.get("provider", "builtin")).strip(),
                    "base_url": body.get("base_url") or None,
                    "secret_ref_uri": body.get("secret_ref_uri") or None,
                    "runtime_api_key": body.get("runtime_api_key") or None,
                }
            )
        return JsonResponse(res)
    except UDBAPIError as exc:
        return JsonResponse({"error": exc.message, "code": exc.code}, status=exc.status_code)
    except Exception as exc:
        return JsonResponse({"error": str(exc)}, status=502)


def settings_view(request: HttpRequest) -> HttpResponse:
    try:
        with _client() as c:
            ctx = _shell_context(c, active_nav="settings", breadcrumb="Settings")
            ctx["providers"] = ctx["nav_providers"]
            ctx["workspace_id"] = settings.UDB_WORKSPACE_ID or "ws_default"
            try:
                ctx["runtime"] = c.get_runtime_settings()
            except Exception:
                ctx["runtime"] = {}
        return render(request, "dashboard/settings.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def command_search(request: HttpRequest) -> JsonResponse:
    """JSON endpoint powering the Ctrl+K command palette across sources and catalog."""
    q = request.GET.get("q", "").strip()
    if not q:
        return JsonResponse({"hits": []})
    hits: list[dict[str, Any]] = []
    try:
        with _client() as c:
            sources = c.list_sources()
            for s in sources:
                if q.lower() in s["name"].lower() or q.lower() in s["provider"].lower():
                    hits.append(
                        {
                            "type": "source",
                            "label": s["name"].upper(),
                            "sub": f"{s['provider']} · {s['database_name']}",
                            "url": f"/sources/{s['id']}/",
                        }
                    )
                if s.get("active_snapshot_id"):
                    for h in c.search(s["active_snapshot_id"], q, limit=8):
                        target = f"/snapshots/{s['active_snapshot_id']}/catalog/?table={h['object_name']}"
                        label = (
                            f"{h['object_name']}.{h['column_name']}"
                            if h.get("column_name")
                            else h["object_name"]
                        )
                        hits.append(
                            {
                                "type": h["entity_type"],
                                "label": label,
                                "sub": f"{s['name']} · {h.get('detail', '')}",
                                "url": target,
                            }
                        )
        return JsonResponse({"hits": hits[:16]})
    except Exception as exc:
        return JsonResponse({"hits": [], "error": str(exc)}, status=502)


def mcp_view(request: HttpRequest) -> HttpResponse:
    """Dedicated MCP Tools tab: live server status, tools catalog, client configs, and playground."""
    try:
        with _client() as c:
            ctx = _shell_context(c, active_nav="mcp", breadcrumb="MCP Tools")
            info = c.get_mcp_info()
            ctx["mcp"] = info
            ctx["mcp_tools_data"] = info.get("tools", [])
            ctx["mcp_tools_json"] = json.dumps(info.get("tools", []))
            ctx["default_source_id"] = (
                ctx["nav_active_source"]["id"] if ctx.get("nav_active_source") else ""
            )
            ctx["initial_tab"] = request.GET.get("tab", "tools")
            ctx["categories"] = list(
                dict.fromkeys(t.get("category", "General") for t in info.get("tools", []))
            )
        return render(request, "dashboard/mcp.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def mcp_call_api(request: HttpRequest) -> JsonResponse:
    """Proxy live MCP tool playground calls to FastAPI."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "POST required"}, status=405)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
        tool_name = str(body.get("tool_name") or "").strip()
        arguments = body.get("arguments") or {}
        with _client() as c:
            res = c.call_mcp_tool(tool_name, arguments)
        return JsonResponse(res)
    except UDBAPIError as exc:
        return JsonResponse({"ok": False, "error": exc.message}, status=exc.status_code)
    except Exception as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=500)
