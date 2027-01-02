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
            "nav_providers": ["mysql", "mariadb", "mongodb", "mssql", "snowflake", "databricks", "custom"],
            "nav_sources": [],
            "nav_active_source": None,
            "nav_active_snapshot_id": None,
            "nav_pending_count": 0,
        },
        status=502,
    )


def _load_provider_catalog(client: UDBClient) -> list[dict[str, Any]]:
    try:
        items = client.list_providers_catalog()
        if items:
            return items
    except Exception:
        pass
    from rad_sdb.core.db_providers import provider_catalog_payload

    return provider_catalog_payload()


def home(request: HttpRequest) -> HttpResponse:
    try:
        with _client() as c:
            ctx = _shell_context(c, active_nav="databases", breadcrumb="Databases")
            catalog = _load_provider_catalog(c)
            ctx["sources"] = ctx["nav_sources"]
            ctx["providers"] = ctx["nav_providers"]
            ctx["provider_catalog"] = catalog
            ctx["provider_catalog_map"] = {p["id"]: p for p in catalog}
            ctx["initial_tab"] = request.GET.get("tab", "store")
            ctx["msg"] = request.GET.get("msg")
            ctx["err"] = request.GET.get("err")
        return render(request, "dashboard/home.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def connections_wizard(request: HttpRequest) -> HttpResponse:
    """Dedicated 2-step Database Connection wizard matching the AI-API Swap UI."""
    try:
        with _client() as c:
            ctx = _shell_context(c, active_nav="databases", breadcrumb="Database Connections")
            catalog = _load_provider_catalog(c)
            ctx["sources"] = ctx["nav_sources"]
            ctx["providers"] = ctx["nav_providers"]
            ctx["provider_catalog"] = catalog
            ctx["provider_catalog_map"] = {p["id"]: p for p in catalog}
            ctx["initial_tab"] = "connection"
            ctx["msg"] = request.GET.get("msg")
            ctx["err"] = request.GET.get("err")
        return render(request, "dashboard/home.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def _extract_source_payload(post: Any) -> dict[str, Any]:
    provider = str(post.get("provider") or "").strip().lower()
    extra_options: dict[str, Any] = {}
    for k in ("dialect", "ssl_mode", "ssl_ca_path", "auth_source", "account", "warehouse", "role", "auth_mode", "private_key_path", "http_path", "catalog", "odbc_driver"):
        v = str(post.get(k) or "").strip()
        if v:
            extra_options[k] = v
    raw_sample = str(post.get("sample_size") or "").strip()
    if raw_sample:
        extra_options["sample_size"] = max(1, min(int(raw_sample), 1000))
    if post.get("trust_server_certificate") == "1":
        extra_options["trust_server_certificate"] = True
    raw_timeout = str(post.get("connect_timeout") or "").strip()
    if raw_timeout:
        extra_options["connect_timeout"] = max(1, min(int(raw_timeout), 60))
    raw_extra = str(post.get("extra_params_json") or "").strip()
    if raw_extra:
        parsed_extra = json.loads(raw_extra)
        if isinstance(parsed_extra, dict):
            extra_options["query_params"] = parsed_extra

    include_schemas = [s.strip() for s in post.getlist("include_schemas") if s.strip()] if hasattr(post, "getlist") else []
    raw_schema = str(post.get("schema_name") or "").strip()
    if raw_schema and raw_schema not in include_schemas:
        include_schemas.append(raw_schema)

    conn_url = str(post.get("connection_url") or "").strip() or None
    raw_pw = str(post.get("password") or "")
    port_raw = str(post.get("port") or "").strip()
    return {
        "name": str(post.get("name") or "").strip(),
        "provider": provider,
        "database_name": str(post.get("database_name") or "").strip(),
        "host": str(post.get("host") or "").strip() or None,
        "port": int(port_raw) if port_raw else None,
        "username": str(post.get("username") or "").strip() or None,
        "password": raw_pw if raw_pw else None,
        "connection_url": conn_url,
        "secret_ref_uri": str(post.get("secret_ref_uri") or "none://").strip() or "none://",
        "include_schemas": include_schemas,
        "extra_options": extra_options,
    }


def source_test_config_api(request: HttpRequest) -> JsonResponse:
    """AJAX proxy testing an unsaved connection config (URL or manual) & discovering schemas."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "message": "POST required"}, status=405)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
        extra = dict(body.get("extra_options") or {})
        raw_params = str(body.get("extra_params_json") or "").strip()
        if raw_params:
            parsed_params = json.loads(raw_params)
            if isinstance(parsed_params, dict):
                extra["query_params"] = parsed_params
        payload: dict[str, Any] = {
            "provider": str(body.get("provider") or "mysql").strip().lower(),
            "database_name": str(body.get("database_name") or "").strip(),
            "host": str(body.get("host") or "").strip() or None,
            "port": int(body["port"]) if str(body.get("port") or "").strip() else None,
            "username": str(body.get("username") or "").strip() or None,
            "password": str(body.get("password") or "") or None,
            "connection_url": str(body.get("connection_url") or "").strip() or None,
            "secret_ref_uri": str(body.get("secret_ref_uri") or "none://").strip() or "none://",
            "extra_options": extra,
        }
        with _client() as c:
            res = c.test_source_config(payload)
        return JsonResponse(res)
    except ValueError as exc:
        return JsonResponse({"ok": False, "message": f"Invalid input: {exc}", "schemas": []}, status=400)
    except UDBAPIError as exc:
        return JsonResponse({"ok": False, "message": exc.message, "schemas": []}, status=exc.status_code)
    except Exception as exc:
        return JsonResponse({"ok": False, "message": str(exc), "schemas": []}, status=500)


def source_create(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return redirect("home")
    try:
        payload = _extract_source_payload(request.POST)
        with _client() as c:
            src = c.create_source(payload)
        return redirect("source_detail", source_id=src["id"])
    except (UDBAPIError, KeyError, ValueError) as exc:
        return redirect(f"/connections/?err={quote_plus(str(exc))}")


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


def source_sync(request: HttpRequest, source_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("source_detail", source_id=source_id)
    next_path = str(request.POST.get("next") or "").strip()
    if not next_path.startswith("/") or next_path.startswith("//"):
        next_path = f"/sources/{source_id}/"
    try:
        force = request.POST.get("force") == "1"
        with _client() as c:
            res = c.sync_source(source_id, force=force)
        msg = str(res.get("message") or "Metadata sync complete.")
        return _redirect_with_msg(next_path, msg)
    except Exception as exc:
        return _redirect_with_msg(next_path, f"Sync failed: {exc}")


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


_DOCS_ALLOWLIST: tuple[dict[str, Any], ...] = (
    {"key": "unified-storage", "label": "Unified Source DB Storage", "filename": "UNIFIED_SOURCE_DATABASE_STORAGE.md", "is_new": True},
    {"key": "centralized-memory", "label": "Centralized Chat Memory", "filename": "CENTRALIZED_CHAT_MEMORY.md", "is_new": True},
    {"key": "external-readme", "label": "External App Quickstart", "filename": "README.md", "is_new": True},
    {"key": "external-architecture", "label": "External App Architecture", "filename": "ARCHITECTURE copy.md", "is_new": True},
    {"key": "external-ui", "label": "External App UI Spec", "filename": "UI.md", "is_new": True},
    {"key": "database-connections", "label": "Database Connections Guide", "filename": "database-connections.md", "is_new": True},
    {"key": "architecture", "label": "Architecture Overview", "filename": "architecture.md", "is_new": False},
    {"key": "getting-started", "label": "Getting Started", "filename": "getting-started.md", "is_new": False},
    {"key": "deployment", "label": "Deployment Guide", "filename": "deployment.md", "is_new": False},
)

_NEW_FEATURES_CATALOG: tuple[dict[str, str], ...] = (
    {
        "title": "Unified Source Database Storage",
        "endpoint": "UDB_STORAGE_MODE=in_db · POST /api/v1/sources/{id}/storage-check",
        "summary": "Stores _udb_* metadata, _udb_chat_sessions, _udb_chat_turns, _udb_memory_summaries, and _udb_memory_context inside the same connected database. Supports dedicated storage_username / storage_secret_ref credentials with zero silent fallback.",
        "href": "/docs/?doc=unified-storage",
        "action": "Read Guide",
    },
    {
        "title": "Centralized Chat Memory & Session APIs",
        "endpoint": "POST/GET/PATCH/DELETE /v1/sessions · /v1/sessions/{id}/messages",
        "summary": "Authoritative server-side memory isolated by (project, user, session), supporting follow-up context (including Ollama), idempotency keys, streaming persistence, legacy full-array compatibility, and admin transcript viewer in Requests & Audit.",
        "href": "/docs/?doc=centralized-memory",
        "action": "Read Guide",
    },
    {
        "title": "Access Policy Output Visibility Rules",
        "endpoint": "PATCH /api/v1/projects/{id} · Projects → Access Policy",
        "summary": "5 independent switches (Response, SQL, Tables, Structure, Trace) strictly enforced on POST /v1/chat/completions (non-stream + SSE) and GET /v1/sessions/{id}/messages.",
        "href": "/projects/",
        "action": "Open Projects",
    },
    {
        "title": "Stripe/Gemini-Style API Key Management",
        "endpoint": "POST/PATCH/DELETE /api/v1/projects/{id}/api-keys · /rotate · /revoke",
        "summary": "Centered floating Create, Created (strict show-once), Edit, and Confirmation modals with scopes, expiration presets, per-key RPM, search/filter/sort, and clear prefix-only 401 guidance.",
        "href": "/projects/",
        "action": "Manage Keys",
    },
    {
        "title": "Update & Sync New Metadata",
        "endpoint": "POST /api/v1/sources/{id}/sync",
        "summary": "Read-only drift detection and incremental schema re-scan with snapshot diff summary and automatic mapping revalidation.",
        "href": "/connections/",
        "action": "View Sources",
    },
    {
        "title": "Source & Catalog Scaling + _udb_* Auto-Allow",
        "endpoint": "Projects → Source & Catalog",
        "summary": "Paginated listing up to 5,000 tables, compact permissions_json save payload, search/status/type filters, and automatic _udb_* allowlisting.",
        "href": "/projects/",
        "action": "Open Catalog",
    },
    {
        "title": "7-Provider Allowlist & MariaDB Hardening",
        "endpoint": "mysql · mariadb · mongodb · mssql · snowflake · databricks · custom",
        "summary": "Native PyMongo connector for MongoDB, passwordless local root (none://), SHOW VIEW information_schema.columns fallback, and exact 1044/1142 GRANT SQL hints.",
        "href": "/connections/",
        "action": "Connect DB",
    },
    {
        "title": "Requests & Audit Excel / CSV Export",
        "endpoint": "GET /projects/{id}/logs/export/?format=xlsx|csv",
        "summary": "Downloads recent runtime requests, admin audit events, and centralized external chat history summary in Excel (.xlsx) or CSV format.",
        "href": "/projects/",
        "action": "Open Projects",
    },
)


def _inline_md_safe(text: str) -> str:
    import html as _html
    import re as _re

    escaped = _html.escape(text)
    escaped = _re.sub(r"`([^`]+)`", r'<code style="background:#f1f5f9;padding:1px 5px;border-radius:4px;font-size:12px;">\1</code>', escaped)
    escaped = _re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    return escaped


def _render_safe_markdown(md_text: str) -> str:
    import html as _html

    lines = md_text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        if line.strip().startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1
            out.append(f'<pre class="ih-pre" style="margin:8px 0;font-size:11.5px;">{_html.escape(chr(10).join(code_lines))}</pre>')
            continue
        if line.startswith("# "):
            out.append(f'<h1 style="font-size:20px;margin:12px 0 8px;">{_inline_md_safe(line[2:].strip())}</h1>')
            i += 1
            continue
        if line.startswith("## "):
            out.append(f'<h2 style="font-size:15.5px;margin:16px 0 6px;border-bottom:1px solid var(--z-border);padding-bottom:4px;">{_inline_md_safe(line[3:].strip())}</h2>')
            i += 1
            continue
        if line.startswith("### "):
            out.append(f'<h3 style="font-size:13.5px;margin:12px 0 4px;color:var(--z-blue-hover);">{_inline_md_safe(line[4:].strip())}</h3>')
            i += 1
            continue
        if line.strip() == "---":
            out.append('<hr style="border:0;border-top:1px solid var(--z-border);margin:14px 0;">')
            i += 1
            continue
        if line.lstrip().startswith("> "):
            quote_lines: list[str] = []
            while i < len(lines) and lines[i].lstrip().startswith("> "):
                quote_lines.append(lines[i].lstrip()[2:])
                i += 1
            out.append(f'<blockquote style="margin:8px 0;padding:8px 12px;border-left:3px solid var(--z-blue);background:var(--z-blue-soft);border-radius:0 6px 6px 0;font-size:12.5px;">{"<br>".join(_inline_md_safe(q) for q in quote_lines)}</blockquote>')
            continue
        if "|" in line and i + 1 < len(lines) and "---" in lines[i + 1] and "|" in lines[i + 1]:
            hdrs = [c.strip() for c in line.strip().strip("|").split("|")]
            i += 2
            rows_html: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                rows_html.append("<tr>" + "".join(f"<td>{_inline_md_safe(c)}</td>" for c in cells) + "</tr>")
                i += 1
            out.append(
                '<div class="table-wrap" style="margin:10px 0;"><table class="pj-table"><thead><tr>'
                + "".join(f"<th>{_inline_md_safe(h)}</th>" for h in hdrs)
                + "</tr></thead><tbody>"
                + "".join(rows_html)
                + "</tbody></table></div>"
            )
            continue
        if line.lstrip().startswith(("- ", "* ")):
            items: list[str] = []
            while i < len(lines) and lines[i].lstrip().startswith(("- ", "* ")):
                items.append(f"<li>{_inline_md_safe(lines[i].lstrip()[2:])}</li>")
                i += 1
            out.append('<ul style="margin:6px 0 8px 18px;display:grid;gap:3px;">' + "".join(items) + "</ul>")
            continue
        para: list[str] = []
        while i < len(lines) and lines[i].strip() and not lines[i].lstrip().startswith(("#", "```", "> ", "- ", "* ", "---")):
            para.append(lines[i])
            i += 1
        out.append(f'<p style="margin:6px 0;">{_inline_md_safe(" ".join(para))}</p>')
    return "\n".join(out)


def docs_view(request: HttpRequest) -> HttpResponse:
    """In-app Docs page covering all newly added RAD-SDB functions and markdown guides."""
    from pathlib import Path

    try:
        with _client() as c:
            ctx = _shell_context(c, active_nav="docs", breadcrumb="Documentation")
        docs_by_key = {d["key"]: d for d in _DOCS_ALLOWLIST}
        req_key = request.GET.get("doc", "unified-storage").strip()
        active_doc = docs_by_key.get(req_key, _DOCS_ALLOWLIST[0])
        docs_dir = Path(__file__).resolve().parents[4] / "docs"
        doc_path = (docs_dir / active_doc["filename"]).resolve()
        if doc_path.parent != docs_dir.resolve() or not doc_path.exists():
            raw_md = f"# {active_doc['label']}\n\nDocument file not found: `docs/{active_doc['filename']}`."
        else:
            raw_md = doc_path.read_text(encoding="utf-8")
        ctx.update(
            {
                "doc_items": _DOCS_ALLOWLIST,
                "active_doc": active_doc,
                "new_features": _NEW_FEATURES_CATALOG,
                "raw_markdown": raw_md,
                "rendered_html": _render_safe_markdown(raw_md),
            }
        )
        return render(request, "dashboard/docs.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)
