"""Django views for the Projects Dashboard, Dedicated Project Workspace (+ Live Chat UI),
and Integration Hub.

Thin SSR layer delegating all state and security checks to FastAPI via UDBClient.
Never renders stored API keys, DB passwords, or customer runtime rows.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote_plus

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render

from rad_sdb.sdk.client import UDBAPIError

from .excel_export import build_csv_bytes, build_xlsx_workbook
from .views import _client, _render_error, _shell_context

_VALID_PROJECT_TABS = frozenset(
    {"overview", "chat", "catalog", "ai", "keys", "policy", "integration", "logs"}
)

# Server-side single-read TTL stash for one-time API key reveals so raw secrets
# NEVER enter Django's signed_cookies browser session cookie.
_ONCE_KEY_TTL_SECONDS = 120.0
_ONCE_KEY_LOCK = threading.Lock()
_ONCE_KEY_STASH: dict[str, tuple[float, str, dict[str, Any]]] = {}


def _stash_once_key(project_id: str, payload: dict[str, Any]) -> str:
    now = time.monotonic()
    token = secrets.token_urlsafe(24)
    with _ONCE_KEY_LOCK:
        expired = [k for k, (exp, _pid, _val) in _ONCE_KEY_STASH.items() if exp <= now]
        for k in expired:
            _ONCE_KEY_STASH.pop(k, None)
        _ONCE_KEY_STASH[token] = (now + _ONCE_KEY_TTL_SECONDS, project_id, payload)
    return token


def _pop_once_key(project_id: str, token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    now = time.monotonic()
    with _ONCE_KEY_LOCK:
        entry = _ONCE_KEY_STASH.pop(str(token), None)
    if entry is None:
        return None
    exp, owner_pid, payload = entry
    if exp <= now or owner_pid != project_id:
        return None
    return payload


def _safe_tab(raw: str, default: str = "overview") -> str:
    clean = (raw or "").strip().lower()
    if clean == "test":
        clean = "chat"
    return clean if clean in _VALID_PROJECT_TABS else default


def _redir(path: str, msg: str = "", *, err: str = "") -> HttpResponse:
    parts = []
    if msg:
        parts.append(f"msg={quote_plus(msg)}")
    if err:
        parts.append(f"err={quote_plus(err)}")
    if not parts:
        return redirect(path)
    sep = "&" if "?" in path else "?"
    return redirect(f"{path}{sep}{'&'.join(parts)}")


def _annotate_readiness(proj: dict[str, Any]) -> dict[str, Any]:
    r = proj.get("readiness") or {}
    checks = [
        bool(r.get("source_ready")),
        bool(r.get("catalog_ready")),
        bool(r.get("permissions_ready")),
        bool(r.get("ai_ready")),
        bool(r.get("api_key_ready")),
    ]
    done = sum(1 for c in checks if c)
    out = dict(proj)
    out["ready_done"] = done
    out["ready_total"] = 5
    out["ready_pct"] = int((done / 5) * 100)
    return out


def _build_integration_examples(base_url: str, project_id: str) -> dict[str, str]:
    endpoint = f"{base_url.rstrip('/')}/v1/chat/completions"
    curl_ex = f"""curl -X POST "{endpoint}" \\
  -H "Authorization: Bearer $RAD_PROJECT_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "model": "rad-project",
    "messages": [{{"role": "user", "content": "Show total records"}}],
    "stream": false
  }}'"""

    python_ex = f"""import os
import requests

resp = requests.post(
    "{endpoint}",
    headers={{
        "Authorization": f"Bearer {{os.environ['RAD_PROJECT_API_KEY']}}",
        "Content-Type": "application/json",
    }},
    json={{
        "model": "rad-project",
        "messages": [{{"role": "user", "content": "Show total records"}}],
        "session_id": "conv-001",
        "stream": False,
        "user": "external-user-123",
    }},
    timeout=60,
)
resp.raise_for_status()
data = resp.json()
print(data["choices"][0]["message"]["content"])"""

    node_ex = f"""// Node.js 18+ server-side only (NEVER expose RAD_PROJECT_API_KEY in browser code)
const resp = await fetch("{endpoint}", {{
  method: "POST",
  headers: {{
    "Authorization": `Bearer ${{process.env.RAD_PROJECT_API_KEY}}`,
    "Content-Type": "application/json",
  }},
  body: JSON.stringify({{
    model: "rad-project",
    messages: [{{ role: "user", content: "Show total records" }}],
    session_id: "conv-001",
    stream: false,
    user: "external-user-123",
  }}),
  signal: AbortSignal.timeout(60000),
}});
if (!resp.ok) throw new Error(`RAD API error: ${{resp.status}}`);
const data = await resp.json();
console.log(data.choices[0].message.content);"""

    php_ex = f"""<?php
// Laravel server-side controller (project: {project_id})
use Illuminate\\Support\\Facades\\Http;

$response = Http::withToken(config('services.rad.project_key'))
    ->acceptJson()
    ->timeout(60)
    ->post('{endpoint}', [
        'model' => 'rad-project',
        'messages' => [
            ['role' => 'user', 'content' => $request->input('message')],
        ],
        'session_id' => $request->input('session_id', 'default'),
        'stream' => false,
        'user' => (string) auth()->id(),
    ]);

$response->throw();
return response()->json($response->json());"""

    sse_ex = f"""import os, requests

with requests.post(
    "{endpoint}",
    headers={{"Authorization": f"Bearer {{os.environ['RAD_PROJECT_API_KEY']}}"}},
    json={{
        "model": "rad-project",
        "messages": [{{"role": "user", "content": "Summarize records"}}],
        "stream": True,
    }},
    stream=True,
    timeout=120,
) as resp:
    resp.raise_for_status()
    for line in resp.iter_lines(decode_unicode=True):
        if line and line.startswith("data: "):
            print(line[6:])  # ends with [DONE]"""

    hmac_ex = f"""import hashlib, hmac, os, secrets, time, requests

user_id = "user-42"
role = "viewer"
ts = str(int(time.time()))
nonce = secrets.token_hex(12)
canonical = f"{{ts}}.{{nonce}}.{{user_id}}.{{role}}".encode()
sig = hmac.new(os.environ["RAD_USER_SIGNING_SECRET"].encode(), canonical, hashlib.sha256).hexdigest()

resp = requests.post(
    "{endpoint}",
    headers={{
        "Authorization": f"Bearer {{os.environ['RAD_PROJECT_API_KEY']}}",
        "X-RAD-User-Id": user_id,
        "X-RAD-User-Role": role,
        "X-RAD-User-Timestamp": ts,
        "X-RAD-User-Nonce": nonce,
        "X-RAD-User-Signature": sig,
    }},
    json={{"messages": [{{"role": "user", "content": "Show orders"}}], "stream": False}},
    timeout=60,
)
resp.raise_for_status()
print(resp.json()["choices"][0]["message"]["content"])"""

    base = base_url.rstrip("/")
    memory_ex = f"""import os, requests

BASE = "{base}"
HEADERS = {{"Authorization": f"Bearer {{os.environ['RAD_PROJECT_API_KEY']}}"}}
USER = "external-user-123"

# 1. Create a fresh isolated session in RAD-SDB
s = requests.post(f"{{BASE}}/v1/sessions", headers=HEADERS, json={{"user": USER, "title": "New Chat"}}, timeout=15)
s.raise_for_status()
session_id = s.json()["session_id"]

# 2. Send ONLY the latest user message (RAD-SDB loads follow-up memory & persists automatically)
r1 = requests.post(f"{{BASE}}/v1/chat/completions", headers=HEADERS, json={{
    "model": "rad-project",
    "session_id": session_id,
    "user": USER,
    "messages": [{{"role": "user", "content": "Show total records"}}],
    "idempotency_key": "turn-001",
    "stream": False,
}}, timeout=60)
print(r1.json()["choices"][0]["message"]["content"])

# 3. Follow-up question (no need to resend history!)
r2 = requests.post(f"{{BASE}}/v1/chat/completions", headers=HEADERS, json={{
    "model": "rad-project",
    "session_id": session_id,
    "user": USER,
    "messages": [{{"role": "user", "content": "Group them by department"}}],
    "stream": False,
}}, timeout=60)
print(r2.json()["choices"][0]["message"]["content"])

# 4. List conversations & load ordered messages later
sessions = requests.get(f"{{BASE}}/v1/sessions", headers=HEADERS, params={{"user": USER}}, timeout=15).json()
history = requests.get(f"{{BASE}}/v1/sessions/{{session_id}}/messages", headers=HEADERS, params={{"user": USER}}, timeout=15).json()"""

    thin_proxy_ex = f"""# Minimal zero-DB FastAPI backend proxy (pip install fastapi uvicorn httpx)
# Chat history, memory, SQL safety, and metadata are ALL managed by RAD-SDB.
import os, httpx
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

RAD_BASE = os.getenv("RAD_API_BASE_URL", "{base}").rstrip("/")
RAD_KEY = os.environ["RAD_PROJECT_API_KEY"]  # rad_pk_... (server-side ONLY)
HEADERS = {{"Authorization": f"Bearer {{RAD_KEY}}"}}

app = FastAPI(title="My Chat App (Zero-DB Proxy)")

class ChatIn(BaseModel):
    content: str
    user: str = "external-user-123"
    stream: bool = False

class SessionIn(BaseModel):
    user: str = "external-user-123"
    title: str = "New conversation"

@app.get("/api/health")
def health():
    r = httpx.get(f"{{RAD_BASE}}/v1/project/me", headers=HEADERS, timeout=10)
    return {{"ok": r.status_code == 200, "rad_sdb": r.json() if r.status_code == 200 else None}}

@app.get("/api/sessions")
def list_sessions(user: str = "external-user-123"):
    r = httpx.get(f"{{RAD_BASE}}/v1/sessions", headers=HEADERS, params={{"user": user}}, timeout=15)
    r.raise_for_status()
    return r.json()["sessions"]

@app.post("/api/sessions", status_code=201)
def create_session(body: SessionIn):
    r = httpx.post(f"{{RAD_BASE}}/v1/sessions", headers=HEADERS, json=body.model_dump(), timeout=15)
    r.raise_for_status()
    return r.json()

@app.get("/api/sessions/{{session_id}}/messages")
def get_messages(session_id: str, user: str = "external-user-123"):
    r = httpx.get(f"{{RAD_BASE}}/v1/sessions/{{session_id}}/messages", headers=HEADERS, params={{"user": user}}, timeout=15)
    if r.status_code == 404:
        raise HTTPException(404, "Session not found")
    r.raise_for_status()
    return r.json()["messages"]

@app.patch("/api/sessions/{{session_id}}")
def rename_session(session_id: str, body: SessionIn):
    r = httpx.patch(f"{{RAD_BASE}}/v1/sessions/{{session_id}}", headers=HEADERS, json=body.model_dump(), timeout=15)
    r.raise_for_status()
    return r.json()

@app.delete("/api/sessions/{{session_id}}")
def delete_session(session_id: str, user: str = "external-user-123"):
    r = httpx.delete(f"{{RAD_BASE}}/v1/sessions/{{session_id}}", headers=HEADERS, params={{"user": user}}, timeout=15)
    r.raise_for_status()
    return r.json()

@app.post("/api/sessions/{{session_id}}/chat")
def send_message(session_id: str, body: ChatIn):
    # Preferred format: send ONLY the latest user message — RAD-SDB loads memory & persists!
    payload = {{
        "model": "rad-project",
        "session_id": session_id,
        "user": body.user,
        "messages": [{{"role": "user", "content": body.content}}],
        "stream": False,
    }}
    r = httpx.post(f"{{RAD_BASE}}/v1/chat/completions", headers=HEADERS, json=payload, timeout=90)
    if r.status_code >= 400:
        raise HTTPException(r.status_code, r.text)
    data = r.json()
    return {{
        "session_id": data["session_id"],
        "answer": data["choices"][0]["message"]["content"],
        "rad_data": data.get("rad_data"),
    }}

# Drop your own HTML/CSS/JS UI inside ./frontend and serve it directly:
app.mount("/", StaticFiles(directory="frontend", html=True), name="ui")"""

    frontend_js_ex = """// Drop-in JavaScript wiring for ANY custom UI (talks only to YOUR thin backend proxy)
const USER_ID = "external-user-123";
let activeSessionId = null;

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || "Request failed");
  return data;
}

// 1. Load sidebar conversation history from RAD-SDB
async function loadSidebar() {
  return await api(`/api/sessions?user=${encodeURIComponent(USER_ID)}`);
}

// 2. Start a brand-new isolated conversation
async function newChat(title = "New conversation") {
  const s = await api("/api/sessions", {
    method: "POST",
    body: JSON.stringify({ user: USER_ID, title }),
  });
  activeSessionId = s.session_id;
  return s;
}

// 3. Load old messages when user clicks a conversation
async function openChat(sessionId) {
  activeSessionId = sessionId;
  return await api(`/api/sessions/${encodeURIComponent(sessionId)}/messages?user=${encodeURIComponent(USER_ID)}`);
}

// 4. Send latest message only (follow-up memory is handled inside RAD-SDB!)
async function sendChat(text) {
  if (!activeSessionId) await newChat();
  return await api(`/api/sessions/${encodeURIComponent(activeSessionId)}/chat`, {
    method: "POST",
    body: JSON.stringify({ content: text, user: USER_ID }),
  });
}

// 5. Rename or delete directly in RAD-SDB
const renameChat = (sid, title) =>
  api(`/api/sessions/${encodeURIComponent(sid)}`, { method: "PATCH", body: JSON.stringify({ user: USER_ID, title }) });
const deleteChat = (sid) =>
  api(`/api/sessions/${encodeURIComponent(sid)}?user=${encodeURIComponent(USER_ID)}`, { method: "DELETE" });"""

    return {
        "curl": curl_ex,
        "python": python_ex,
        "node": node_ex,
        "php": php_ex,
        "sse": sse_ex,
        "hmac": hmac_ex,
        "memory": memory_ex,
        "thin_proxy": thin_proxy_ex,
        "frontend_js": frontend_js_ex,
    }


def projects_list_view(request: HttpRequest) -> HttpResponse:
    """Projects Dashboard + separate Project Workspaces directory."""
    try:
        status_f = request.GET.get("status", "").strip()
        source_f = request.GET.get("source_id", "").strip()
        ai_f = request.GET.get("ai_provider", "").strip()
        key_f = request.GET.get("key_status", "").strip()
        search_f = request.GET.get("q", "").strip()
        raw_archived = request.GET.get("archived")
        # Default to showing archived projects when no explicit status filter is chosen
        # so created projects (e.g. ERP) never appear "missing" on /projects/.
        show_archived = (raw_archived != "0") if not status_f else (raw_archived == "1")
        with _client() as c:
            ctx = _shell_context(c, active_nav="projects", breadcrumb="Projects")
            summary = c.get_projects_summary()
            raw_projects = c.list_projects(
                status=status_f or None,
                source_id=source_f or None,
                ai_provider=ai_f or None,
                key_status=key_f or None,
                search=search_f or None,
                include_archived=show_archived,
            )
            projects = [_annotate_readiness(p) for p in raw_projects]
            total = max(1, int(summary.get("total_projects") or 0))
            sc = summary.get("status_counts") or {}
            dist_pct = {
                "active": round((sc.get("active", 0) / total) * 100, 1),
                "draft": round((sc.get("draft", 0) / total) * 100, 1),
                "paused": round((sc.get("paused", 0) / total) * 100, 1),
                "archived": round(((sc.get("archived", 0) + sc.get("deletion_pending", 0)) / total) * 100, 1),
            }
            ctx.update(
                {
                    "summary": summary,
                    "dist_pct": dist_pct,
                    "projects": projects,
                    "filters": {
                        "status": status_f,
                        "source_id": source_f,
                        "ai_provider": ai_f,
                        "key_status": key_f,
                        "q": search_f,
                        "archived": show_archived,
                    },
                    "msg": request.GET.get("msg"),
                    "err": request.GET.get("err"),
                }
            )
        return render(request, "dashboard/projects.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def project_wizard_view(request: HttpRequest) -> HttpResponse:
    try:
        with _client() as c:
            if request.method == "POST":
                name = request.POST.get("name", "").strip()
                desc = request.POST.get("description", "").strip()
                ext_ref = request.POST.get("external_ref", "").strip() or None
                source_id = request.POST.get("source_id", "").strip() or None
                trust_mode = request.POST.get("trust_mode", "shared_project").strip()
                inherit_global = request.POST.get("inherit_global_ai", "1") == "1"
                created = c.create_project(
                    {
                        "name": name,
                        "description": desc,
                        "external_ref": ext_ref,
                        "source_id": source_id,
                        "trust_mode": trust_mode,
                        "inherit_global_ai": inherit_global,
                        "expose_sql": request.POST.get("expose_sql") == "1",
                    }
                )
                return _redir(
                    f"/projects/{created['id']}/",
                    msg="Project workspace created. Complete snapshot, allowed tables, AI model, and API key setup.",
                )
            ctx = _shell_context(c, active_nav="projects", breadcrumb="New Project")
            ctx["err"] = request.GET.get("err")
        return render(request, "dashboard/project_wizard.html", ctx)
    except UDBAPIError as exc:
        return _redir("/projects/new/", err=exc.message)
    except Exception as exc:
        return _render_error(request, exc)


def project_detail_view(request: HttpRequest, project_id: str) -> HttpResponse:
    """Dedicated per-project workspace with segmented tabs & interactive Live Chat UI."""
    try:
        tab = _safe_tab(request.GET.get("tab", "overview"))
        once_token = request.session.pop(f"rad_once_key_{project_id}", None)
        once_key_info = _pop_once_key(project_id, once_token if isinstance(once_token, str) else None)
        with _client() as c:
            ctx = _shell_context(c, active_nav="projects", breadcrumb="Project Workspace")
            project = _annotate_readiness(c.get_project(project_id))
            snapshots: list[dict[str, Any]] = []
            catalog_tables: list[dict[str, Any]] = []
            if project.get("source_id"):
                try:
                    snapshots = c.list_snapshots(project["source_id"])
                except Exception:
                    snapshots = []
            if project.get("active_snapshot_id"):
                try:
                    offset = 0
                    catalog_tables = []
                    while offset < 5000:
                        objs = c.list_objects(project["active_snapshot_id"], limit=500, offset=offset)
                        items = objs.get("items") or []
                        catalog_tables.extend(items)
                        next_off = objs.get("next_offset")
                        if not items or next_off is None:
                            break
                        offset = int(next_off)
                except Exception:
                    catalog_tables = []

            perm_map = {
                p["table_name"].lower(): p for p in (project.get("permissions") or [])
            }
            table_rows: list[dict[str, Any]] = []
            allowed_table_names: list[str] = []
            for obj in catalog_tables:
                tname = obj.get("name", "")
                is_udb = tname.lower().startswith("_udb_")
                p = perm_map.get(tname.lower())
                # Auto-allow _udb_* metadata tables by default when no explicit policy row exists yet
                is_allowed = bool(p.get("is_allowed", False)) if p is not None else is_udb
                if is_allowed:
                    allowed_table_names.append(tname)
                table_rows.append(
                    {
                        "schema_name": obj.get("schema_name", ""),
                        "table_name": tname,
                        "object_type": obj.get("object_type", "table"),
                        "column_count": len(obj.get("columns") or []),
                        "is_allowed": is_allowed,
                        "is_udb": is_udb,
                        "blocked_columns": ", ".join((p or {}).get("blocked_columns") or []),
                    }
                )
            # Show _udb_* metadata tables first so users immediately see & manage them
            table_rows.sort(
                key=lambda r: (0 if r["is_udb"] else 1, r["schema_name"].lower(), r["table_name"].lower())
            )

            starter_prompts = [f"Show sample records from {t}" for t in allowed_table_names[:4]]
            if not starter_prompts and allowed_table_names:
                starter_prompts = [f"List {allowed_table_names[0]}"]
            elif not starter_prompts:
                starter_prompts = ["Show total records"]

            requests_log = c.get_project_requests(project_id, limit=40)
            audit_log = c.get_project_audit(project_id, limit=40)
            external_sessions: list[dict[str, Any]] = []
            selected_session_detail: dict[str, Any] | None = None
            if tab == "logs":
                try:
                    external_sessions = c.get_project_sessions(project_id, limit=50)
                except Exception:
                    external_sessions = []
                sel_sid = request.GET.get("chat_session", "").strip()
                sel_user = request.GET.get("chat_user", "").strip() or "_shared"
                if sel_sid:
                    try:
                        selected_session_detail = c.get_project_session_messages(
                            project_id, sel_sid, user=sel_user, limit=200
                        )
                    except Exception:
                        selected_session_detail = None
            err_cnt = sum(1 for r in requests_log if int(r.get("status_code") or 0) >= 400)
            avg_ms = (
                round(sum(float(r.get("duration_ms") or 0.0) for r in requests_log) / len(requests_log), 1)
                if requests_log
                else 0.0
            )
            ai_presets = (ctx.get("nav_ai") or {}).get("presets") or []
            global_saved_providers = [
                conn
                for conn in ((ctx.get("nav_ai") or {}).get("connections") or [])
                if isinstance(conn, dict) and conn.get("id")
            ]
            presets_map = {
                p["id"]: {
                    "label": p.get("label", p["id"]),
                    "default_model": p.get("default_model", ""),
                    "default_base_url": p.get("default_base_url", ""),
                    "default_env_var": p.get("default_env_var", ""),
                    "requires_key": bool(p.get("requires_key", True)),
                    "available_models": list(p.get("available_models") or []),
                }
                for p in ai_presets
                if isinstance(p, dict) and p.get("id")
            }
            examples = _build_integration_examples(ctx.get("api_url", "http://127.0.0.1:8000"), project_id)

            ctx.update(
                {
                    "breadcrumb": f"Projects / {project['name']}",
                    "project": project,
                    "tab": tab,
                    "snapshots": snapshots,
                    "table_rows": table_rows,
                    "allowed_table_names": allowed_table_names,
                    "starter_prompts": starter_prompts,
                    "requests_log": requests_log,
                    "audit_log": audit_log,
                    "external_sessions": external_sessions,
                    "selected_session_detail": selected_session_detail,
                    "proj_stats": {
                        "requests": len(requests_log),
                        "errors": err_cnt,
                        "avg_ms": avg_ms,
                    },
                    "ai_presets": ai_presets,
                    "global_saved_providers": global_saved_providers,
                    "ai_presets_map": presets_map,
                    "ai_presets_json": json.dumps(presets_map),
                    "examples": examples,
                    "once_key_info": once_key_info,
                    "once_secret": once_key_info.get("secret") if once_key_info else None,
                    "ai_test_result": request.session.pop(f"rad_test_ai_{project_id}", None),
                    "msg": request.GET.get("msg"),
                    "err": request.GET.get("err"),
                }
            )
        return render(request, "dashboard/project_detail.html", ctx)
    except UDBAPIError as exc:
        return _redir("/projects/", err=exc.message)
    except Exception as exc:
        return _render_error(request, exc)


def project_update_action(request: HttpRequest, project_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("project_detail", project_id=project_id)
    tab = _safe_tab(request.POST.get("tab", "overview"))
    try:
        payload: dict[str, Any] = {}
        for field in ("name", "description", "external_ref", "source_id", "active_snapshot_id", "trust_mode"):
            if field in request.POST:
                payload[field] = request.POST.get(field, "").strip() or None
        if "max_rows" in request.POST and request.POST["max_rows"].strip():
            payload["max_rows"] = int(request.POST["max_rows"])
        if "rate_limit_rpm" in request.POST and request.POST["rate_limit_rpm"].strip():
            payload["rate_limit_rpm"] = int(request.POST["rate_limit_rpm"])
        if "expose_response_present" in request.POST:
            payload["expose_response"] = request.POST.get("expose_response") == "1"
        if "expose_sql_present" in request.POST:
            payload["expose_sql"] = request.POST.get("expose_sql") == "1"
        if "expose_tables_present" in request.POST:
            payload["expose_tables"] = request.POST.get("expose_tables") == "1"
        if "expose_structure_present" in request.POST:
            payload["expose_structure"] = request.POST.get("expose_structure") == "1"
        if "expose_trace_present" in request.POST:
            payload["expose_trace"] = request.POST.get("expose_trace") == "1"
        if "allow_system_catalogs_present" in request.POST:
            payload["allow_system_catalogs"] = request.POST.get("allow_system_catalogs") == "1"
        if request.POST.get("user_signing_secret", "").strip():
            payload["user_signing_secret"] = request.POST["user_signing_secret"].strip()
        with _client() as c:
            c.update_project(project_id, payload)
        return _redir(f"/projects/{project_id}/?tab={tab}", msg="Project workspace updated.")
    except ValueError:
        return _redir(f"/projects/{project_id}/?tab={tab}", err="Numeric fields must be valid whole numbers.")
    except UDBAPIError as exc:
        return _redir(f"/projects/{project_id}/?tab={tab}", err=exc.message)
    except Exception as exc:
        return _redir(f"/projects/{project_id}/?tab={tab}", err=str(exc))


def project_permissions_action(request: HttpRequest, project_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("project_detail", project_id=project_id)
    try:
        raw_json = str(request.POST.get("permissions_json") or "").strip()
        entries: list[dict[str, Any]] = []
        if raw_json:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    clean_t = str(item.get("table_name") or "").strip()
                    if not clean_t:
                        continue
                    raw_b = item.get("blocked_columns") or []
                    if isinstance(raw_b, str):
                        blocked_cols = [c.strip() for c in raw_b.split(",") if c.strip()]
                    else:
                        blocked_cols = [str(c).strip() for c in raw_b if str(c).strip()]
                    entries.append(
                        {
                            "schema_name": str(item.get("schema_name") or "").strip(),
                            "table_name": clean_t,
                            "is_allowed": bool(item.get("is_allowed", False)),
                            "blocked_columns": blocked_cols,
                        }
                    )
        else:
            allowed_set = {t.strip().lower() for t in request.POST.getlist("allowed_tables")}
            table_names = request.POST.getlist("all_tables")
            schema_names = request.POST.getlist("all_schemas")
            for idx, tname in enumerate(table_names):
                clean_t = tname.strip()
                if not clean_t:
                    continue
                sname = schema_names[idx].strip() if idx < len(schema_names) else ""
                raw_blocked = request.POST.get(f"blocked_{clean_t}", "")
                blocked_cols = [c.strip() for c in raw_blocked.split(",") if c.strip()]
                entries.append(
                    {
                        "schema_name": sname,
                        "table_name": clean_t,
                        "is_allowed": clean_t.lower() in allowed_set,
                        "blocked_columns": blocked_cols,
                    }
                )
        with _client() as c:
            c.update_project_permissions(project_id, entries)
        return _redir(f"/projects/{project_id}/?tab=catalog", msg="Table & column policy saved.")
    except UDBAPIError as exc:
        return _redir(f"/projects/{project_id}/?tab=catalog", err=exc.message)
    except Exception as exc:
        return _redir(f"/projects/{project_id}/?tab=catalog", err=str(exc))


def project_role_action(request: HttpRequest, project_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("project_detail", project_id=project_id)
    action = request.POST.get("action", "upsert").strip()
    role_name = request.POST.get("role_name", "").strip().lower()
    try:
        with _client() as c:
            if action == "delete" and role_name:
                c.delete_project_role(project_id, role_name)
                return _redir(f"/projects/{project_id}/?tab=policy", msg=f"Role '{role_name}' removed.")
            raw_tables = request.POST.get("allowed_tables", "")
            tables = [t.strip() for t in raw_tables.split(",") if t.strip()]
            max_r = request.POST.get("max_rows", "").strip()
            c.upsert_project_role(
                project_id,
                role_name,
                {
                    "allowed_tables": tables,
                    "max_rows": int(max_r) if max_r else None,
                },
            )
        return _redir(f"/projects/{project_id}/?tab=policy", msg=f"Role policy '{role_name}' saved.")
    except UDBAPIError as exc:
        return _redir(f"/projects/{project_id}/?tab=policy", err=exc.message)
    except Exception as exc:
        return _redir(f"/projects/{project_id}/?tab=policy", err=str(exc))


def project_ai_action(request: HttpRequest, project_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("project_detail", project_id=project_id)
    action = request.POST.get("action", "save")
    try:
        with _client() as c:
            if action == "test":
                res = c.test_project_ai_config(project_id)
                request.session[f"rad_test_ai_{project_id}"] = res
                return _redir(f"/projects/{project_id}/?tab=ai")
            if action == "delete":
                c.delete_project_ai_config(project_id)
                return _redir(
                    f"/projects/{project_id}/?tab=ai",
                    msg="Project-specific AI configuration deleted. Reverted to Inherit Global.",
                )
            if action == "connect_global":
                target_id = request.POST.get("provider_id", "").strip().lower()
                ai_state = c.get_ai_config()
                match = next(
                    (
                        conn
                        for conn in (ai_state.get("connections") or [])
                        if str(conn.get("id") or "").lower() == target_id
                    ),
                    None,
                )
                if match is None:
                    return _redir(
                        f"/projects/{project_id}/?tab=ai",
                        err="Selected provider was not found in global AI API Providers.",
                    )
                c.update_project_ai_config(
                    project_id,
                    {
                        "inherit_global_ai": False,
                        "provider": str(match.get("id") or "builtin"),
                        "model": str(match.get("model") or match.get("default_model") or ""),
                        "base_url": str(match.get("base_url") or match.get("default_base_url") or ""),
                        "secret_ref_uri": str(match.get("secret_ref_uri") or "none://"),
                        "temperature": float((ai_state.get("config") or {}).get("temperature") or 0.0),
                        "max_rows": int((ai_state.get("config") or {}).get("max_rows") or 200),
                    },
                )
                return _redir(
                    f"/projects/{project_id}/?tab=ai",
                    msg=f"Connected '{match.get('label') or target_id}' ({match.get('model')}) from AI API Providers.",
                )
            inherit = request.POST.get("inherit_global_ai") == "1"
            payload: dict[str, Any] = {"inherit_global_ai": inherit}
            if not inherit:
                payload.update(
                    {
                        "provider": request.POST.get("provider", "builtin").strip(),
                        "model": request.POST.get("model", "").strip(),
                        "base_url": request.POST.get("base_url", "").strip(),
                        "api_key": request.POST.get("api_key", "").strip(),
                        "secret_ref_uri": request.POST.get("secret_ref_uri", "none://").strip() or "none://",
                        "temperature": float(request.POST.get("temperature") or 0.0),
                        "max_rows": int(request.POST.get("max_rows") or 200),
                    }
                )
            c.update_project_ai_config(project_id, payload)
            if request.POST.get("test_after_save") == "1":
                res = c.test_project_ai_config(project_id)
                request.session[f"rad_test_ai_{project_id}"] = res
                return _redir(f"/projects/{project_id}/?tab=ai", msg="AI configuration saved and tested.")
        return _redir(f"/projects/{project_id}/?tab=ai", msg="AI configuration saved.")
    except UDBAPIError as exc:
        return _redir(f"/projects/{project_id}/?tab=ai", err=exc.message)
    except Exception as exc:
        return _redir(f"/projects/{project_id}/?tab=ai", err=str(exc))


def project_ai_models_api(request: HttpRequest, project_id: str) -> JsonResponse:
    """AJAX proxy returning live/preset models for the project AI Model wizard."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "POST required"}, status=405)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
        with _client() as c:
            res = c.list_project_ai_models(
                project_id,
                {
                    "provider": str(body.get("provider") or "builtin"),
                    "base_url": str(body.get("base_url") or ""),
                    "api_key": str(body.get("api_key") or ""),
                },
            )
        return JsonResponse(res)
    except UDBAPIError as exc:
        return JsonResponse({"models": [], "source": "error", "message": exc.message}, status=exc.status_code)
    except Exception as exc:
        return JsonResponse({"models": [], "source": "error", "message": str(exc)}, status=500)


def project_key_action(request: HttpRequest, project_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("project_detail", project_id=project_id)
    action = request.POST.get("action", "create")
    key_id = request.POST.get("key_id", "").strip()
    try:
        with _client() as c:
            if action == "create":
                exp_mode = request.POST.get("expiration_mode", "never").strip()
                exp_days = request.POST.get("expires_in_days", "").strip()
                custom_date = request.POST.get("expires_custom_date", "").strip()
                rpm_val = request.POST.get("rate_limit_rpm", "").strip()
                scopes = [s.strip() for s in request.POST.getlist("scopes") if s.strip()] or ["chat"]
                create_payload: dict[str, Any] = {
                    "name": request.POST.get("name", "default").strip() or "default",
                    "scopes": scopes,
                    "rate_limit_rpm": int(rpm_val) if rpm_val else None,
                }
                if exp_mode == "custom" and custom_date:
                    create_payload["expires_at"] = custom_date
                elif exp_mode in ("7", "30", "60", "90"):
                    create_payload["expires_in_days"] = int(exp_mode)
                elif exp_days:
                    create_payload["expires_in_days"] = int(exp_days)
                res = c.create_project_api_key(project_id, create_payload)
                ak = res.get("api_key") or {}
                raw_sec = res["secret"]
                request.session[f"rad_once_key_{project_id}"] = _stash_once_key(
                    project_id,
                    {
                        "secret": raw_sec,
                        "name": ak.get("name", "default"),
                        "id": ak.get("id", ""),
                        "prefix": ak.get("key_prefix", ""),
                        "scopes": ak.get("scopes") or ["chat"],
                        "rate_limit_rpm": ak.get("rate_limit_rpm"),
                        "status": ak.get("status", "active"),
                        "created_at": str(ak.get("created_at") or "")[:19],
                        "expires_at": str(ak.get("expires_at") or "")[:10] if ak.get("expires_at") else "Never",
                        "is_rotated": False,
                        "env_line": f"RAD_PROJECT_API_KEY={raw_sec}",
                    },
                )
                return _redir(
                    f"/projects/{project_id}/?tab=keys",
                    msg="API key created successfully.",
                )
            if action == "edit" and key_id:
                rpm_val = request.POST.get("rate_limit_rpm", "").strip()
                payload: dict[str, Any] = {
                    "name": request.POST.get("name", "").strip(),
                    "rate_limit_rpm": int(rpm_val) if rpm_val else None,
                }
                scopes_edit = [s.strip() for s in request.POST.getlist("scopes") if s.strip()]
                if scopes_edit:
                    payload["scopes"] = scopes_edit
                exp_mode = request.POST.get("expiration_mode", "keep").strip()
                custom_date = request.POST.get("expires_custom_date", "").strip()
                if exp_mode == "never":
                    payload["clear_expires_at"] = True
                elif exp_mode == "custom" and custom_date:
                    payload["expires_at"] = custom_date
                elif exp_mode in ("7", "30", "60", "90"):
                    payload["expires_in_days"] = int(exp_mode)
                c.update_project_api_key(project_id, key_id, payload)
                return _redir(f"/projects/{project_id}/?tab=keys", msg="API key updated.")
            if action == "rotate" and key_id:
                res = c.rotate_project_api_key(project_id, key_id)
                ak = res.get("api_key") or {}
                raw_sec = res["secret"]
                request.session[f"rad_once_key_{project_id}"] = _stash_once_key(
                    project_id,
                    {
                        "secret": raw_sec,
                        "name": ak.get("name", "default"),
                        "id": ak.get("id", ""),
                        "prefix": ak.get("key_prefix", ""),
                        "scopes": ak.get("scopes") or ["chat"],
                        "rate_limit_rpm": ak.get("rate_limit_rpm"),
                        "status": ak.get("status", "active"),
                        "created_at": str(ak.get("created_at") or "")[:19],
                        "expires_at": str(ak.get("expires_at") or "")[:19] if ak.get("expires_at") else "Never",
                        "is_rotated": True,
                        "env_line": f"RAD_PROJECT_API_KEY={raw_sec}",
                    },
                )
                return _redir(
                    f"/projects/{project_id}/?tab=keys",
                    msg="API key rotated. Copy your new full key from the popup dialog — the previous key is revoked.",
                )
            if action == "revoke" and key_id:
                c.revoke_project_api_key(project_id, key_id)
                return _redir(f"/projects/{project_id}/?tab=keys", msg="API key revoked.")
            if action == "delete" and key_id:
                c.delete_project_api_key(project_id, key_id)
                return _redir(f"/projects/{project_id}/?tab=keys", msg="API key permanently deleted.")
        return _redir(f"/projects/{project_id}/?tab=keys")
    except UDBAPIError as exc:
        return _redir(f"/projects/{project_id}/?tab=keys", err=exc.message)
    except Exception as exc:
        return _redir(f"/projects/{project_id}/?tab=keys", err=str(exc))


def project_status_action(request: HttpRequest, project_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("project_detail", project_id=project_id)
    action = request.POST.get("action", "").strip()
    try:
        with _client() as c:
            if action == "delete_permanent":
                if request.POST.get("confirm_delete") != "yes":
                    return _redir(
                        f"/projects/{project_id}/?tab=overview",
                        err="Check the confirmation box to permanently delete this project.",
                    )
                c.delete_project(project_id, confirm=True)
                return _redir(
                    "/projects/",
                    msg="Project permanently deleted from RAD-SDB. External database was not touched.",
                )
            res = c.change_project_status(project_id, action)
        return _redir(
            f"/projects/{project_id}/",
            msg=f"Project status is now '{res['project']['status']}'.",
        )
    except UDBAPIError as exc:
        return _redir(f"/projects/{project_id}/", err=exc.message)
    except Exception as exc:
        return _redir(f"/projects/{project_id}/", err=str(exc))


def project_test_chat_action(request: HttpRequest, project_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect(f"/projects/{project_id}/?tab=chat")
    return redirect(f"/projects/{project_id}/?tab=chat")


def project_chat_history_api(request: HttpRequest, project_id: str) -> JsonResponse:
    """Return persisted Workspace Live Chat turns so history survives refreshes/restarts."""
    try:
        with _client() as c:
            res = c.get_project_test_chat_history(project_id)
        return JsonResponse(res)
    except UDBAPIError as exc:
        return JsonResponse({"turns": [], "error": exc.message}, status=exc.status_code)
    except Exception as exc:
        return JsonResponse({"turns": [], "error": str(exc)}, status=500)


def project_chat_send_api(request: HttpRequest, project_id: str) -> JsonResponse:
    """AJAX proxy for the Project Workspace interactive Live Chat UI."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "POST required"}, status=405)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
        question = str(body.get("question") or "").strip()
        sim_role = str(body.get("simulate_role") or "").strip() or None
        max_rows_raw = body.get("max_rows")
        max_tables_raw = body.get("max_context_tables")
        if not question:
            return JsonResponse({"ok": False, "error": "Please enter a question."}, status=400)
        with _client() as c:
            res = c.test_project_chat(
                project_id,
                question,
                simulate_role=sim_role,
                max_rows=int(max_rows_raw) if max_rows_raw not in (None, "") else None,
                max_context_tables=int(max_tables_raw) if max_tables_raw not in (None, "") else None,
            )
        return JsonResponse(res)
    except (ValueError, TypeError):
        return JsonResponse({"ok": False, "error": "Invalid numeric parameter."}, status=400)
    except UDBAPIError as exc:
        return JsonResponse({"ok": False, "error": exc.message}, status=exc.status_code)
    except Exception as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=500)


def project_chat_clear_api(request: HttpRequest, project_id: str) -> JsonResponse:
    """Clear only the admin test-chat thread for this project workspace."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "POST required"}, status=405)
    try:
        with _client() as c:
            res = c.clear_project_test_chat(project_id)
        return JsonResponse(res)
    except UDBAPIError as exc:
        return JsonResponse({"ok": False, "error": exc.message}, status=exc.status_code)
    except Exception as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=500)


def project_scan_action(request: HttpRequest, project_id: str) -> HttpResponse:
    if request.method != "POST":
        return redirect("project_detail", project_id=project_id)
    try:
        with _client() as c:
            proj = c.get_project(project_id)
            if not proj.get("source_id"):
                return _redir(f"/projects/{project_id}/?tab=catalog", err="Select a database source first.")
            res = c.trigger_scan(proj["source_id"], trigger="manual")
            snap_id = (res.get("snapshot") or {}).get("id")
            if snap_id:
                c.update_project(project_id, {"active_snapshot_id": snap_id})
        return _redir(f"/projects/{project_id}/?tab=catalog", msg="Schema scan completed and linked to project.")
    except UDBAPIError as exc:
        return _redir(f"/projects/{project_id}/?tab=catalog", err=exc.message)
    except Exception as exc:
        return _redir(f"/projects/{project_id}/?tab=catalog", err=str(exc))


def project_logs_export(request: HttpRequest, project_id: str) -> HttpResponse:
    """Download Requests & Audit report as a multi-sheet Excel (.xlsx) or CSV (.csv)."""
    fmt = request.GET.get("format", "xlsx").strip().lower()
    if fmt not in ("xlsx", "csv"):
        fmt = "xlsx"
    try:
        with _client() as c:
            project = c.get_project(project_id)
            requests_log = c.get_project_requests(project_id, limit=200)
            audit_log = c.get_project_audit(project_id, limit=200)

        safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(project.get("name") or project_id)).strip("_") or "project"
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        err_cnt = sum(1 for r in requests_log if int(r.get("status_code") or 0) >= 400)
        avg_ms = (
            round(sum(float(r.get("duration_ms") or 0.0) for r in requests_log) / len(requests_log), 2)
            if requests_log
            else 0.0
        )

        req_headers = [
            "Timestamp (UTC)",
            "Request ID",
            "Endpoint",
            "HTTP Status",
            "Mode",
            "Latency (ms)",
            "Provider",
            "Model",
            "Prompt Tokens",
            "Completion Tokens",
            "Total Tokens",
            "Error Code",
        ]
        req_rows = [
            [
                r.get("created_at") or "",
                r.get("request_id") or "",
                r.get("endpoint") or "",
                int(r.get("status_code") or 0),
                "SSE" if r.get("stream") else "JSON",
                float(r.get("duration_ms") or 0.0),
                r.get("provider_used") or "",
                r.get("model_used") or "",
                r.get("prompt_tokens") if r.get("prompt_tokens") is not None else "",
                r.get("completion_tokens") if r.get("completion_tokens") is not None else "",
                r.get("total_tokens") if r.get("total_tokens") is not None else "",
                r.get("error_code") or "",
            ]
            for r in requests_log
        ]

        aud_headers = ["Timestamp (UTC)", "Action", "Actor", "Details"]
        aud_rows = [
            [
                a.get("created_at") or "",
                a.get("action") or "",
                a.get("actor") or "",
                json.dumps(a.get("details") or {}, ensure_ascii=False),
            ]
            for a in audit_log
        ]

        if fmt == "csv":
            combined_headers = ["Record Type", "Timestamp (UTC)", "Action / Endpoint", "Actor / Request ID", "Status / Error", "Latency (ms)", "Details"]
            combined_rows = [
                ["REQUEST", r[0], r[2], r[1], f"{r[3]} {r[11]}".strip(), r[5], f"{r[4]} · {r[6]}/{r[7]}"]
                for r in req_rows
            ] + [
                ["AUDIT", a[0], a[1], a[2], "", "", a[3]]
                for a in aud_rows
            ]
            data = build_csv_bytes(combined_headers, combined_rows)
            resp = HttpResponse(data, content_type="text/csv; charset=utf-8")
            resp["Content-Disposition"] = f'attachment; filename="{safe_name}_requests_audit_{stamp}.csv"'
            return resp

        summary_headers = ["Metric", "Value"]
        summary_rows = [
            ["Project Name", project.get("name") or ""],
            ["Project ID", project.get("id") or project_id],
            ["Status", project.get("status") or ""],
            ["Source", project.get("source_name") or "Unbound"],
            ["AI Provider / Model", f"{project.get('ai_provider') or 'builtin'} / {project.get('ai_model') or ''}".strip(" /")],
            ["Exported At (UTC)", datetime.now(UTC).isoformat(timespec="seconds")],
            ["Total Requests Exported", len(requests_log)],
            ["Error Requests (HTTP >= 400)", err_cnt],
            ["Average Latency (ms)", avg_ms],
            ["Total Audit Events Exported", len(audit_log)],
        ]
        xlsx_bytes = build_xlsx_workbook(
            [
                ("Summary", summary_headers, summary_rows),
                ("Requests", req_headers, req_rows),
                ("Audit Trail", aud_headers, aud_rows),
            ]
        )
        resp = HttpResponse(
            xlsx_bytes,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp["Content-Disposition"] = f'attachment; filename="{safe_name}_requests_audit_{stamp}.xlsx"'
        return resp
    except UDBAPIError as exc:
        return _redir(f"/projects/{project_id}/?tab=logs", err=exc.message)
    except Exception as exc:
        return _redir(f"/projects/{project_id}/?tab=logs", err=str(exc))


def integrations_view(request: HttpRequest) -> HttpResponse:
    """Professional Integration Hub with flow diagram, endpoints, error matrix, examples & tester."""
    try:
        selected_id = request.GET.get("project_id", "").strip()
        log_proj_f = request.GET.get("log_project", "").strip()
        log_status_f = request.GET.get("log_status", "").strip()
        log_err_f = request.GET.get("log_error", "").strip()
        with _client() as c:
            ctx = _shell_context(c, active_nav="integrations", breadcrumb="Integration")
            overview = c.get_integrations_overview(
                project_id=log_proj_f or None,
                status_code=int(log_status_f) if log_status_f.isdigit() else None,
                error_code=log_err_f or None,
            )
            projects = [_annotate_readiness(p) for p in (overview.get("projects") or [])]
            selected = None
            if selected_id:
                selected = next((p for p in projects if p["id"] == selected_id), None)
            if selected is None and projects:
                selected = projects[0]
            base_url = overview.get("api_base_url") or ctx.get("api_url", "http://127.0.0.1:8000")
            examples = _build_integration_examples(base_url, selected["id"] if selected else "proj_xxx")
            diag = request.session.pop("rad_int_diag", None)
            ctx.update(
                {
                    "overview": overview,
                    "hub_summary": overview.get("summary") or {},
                    "endpoints": overview.get("endpoints") or [],
                    "error_codes": overview.get("error_codes") or [],
                    "projects": projects,
                    "selected_project": selected,
                    "examples": examples,
                    "diag": diag,
                    "recent_requests": overview.get("recent_requests") or [],
                    "log_filters": {
                        "project_id": log_proj_f,
                        "status": log_status_f,
                        "error_code": log_err_f,
                    },
                    "msg": request.GET.get("msg"),
                    "err": request.GET.get("err"),
                }
            )
        return render(request, "dashboard/integrations.html", ctx)
    except Exception as exc:
        return _render_error(request, exc)


def integrations_test_action(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return redirect("integrations_view")
    project_id = request.POST.get("project_id", "").strip()
    question = request.POST.get("question", "").strip() or None
    try:
        with _client() as c:
            res = c.test_public_api_readiness(project_id, question=question)
        request.session["rad_int_diag"] = res
        return redirect(f"/integrations/?project_id={quote_plus(project_id)}")
    except UDBAPIError as exc:
        return _redir(f"/integrations/?project_id={quote_plus(project_id)}", err=exc.message)
    except Exception as exc:
        return _redir(f"/integrations/?project_id={quote_plus(project_id)}", err=str(exc))
