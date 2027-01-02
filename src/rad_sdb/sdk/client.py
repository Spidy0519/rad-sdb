"""HTTP client wrapping ``/api/v1`` endpoints for scripts, CLI, and Django dashboard."""

from __future__ import annotations

from typing import Any

import httpx


class UDBAPIError(RuntimeError):
    """Raised when the UDIP API returns a non-2xx response."""

    def __init__(self, status_code: int, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"[{status_code}] {code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


class UDBClient:
    """Synchronous client for UDIP ``/api/v1``."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        *,
        token: str | None = None,
        workspace_id: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if workspace_id:
            headers["X-Workspace-Id"] = workspace_id
        self._client = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout)

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        resp = self._client.request(method, path, **kwargs)
        if resp.status_code >= 400:
            try:
                body = resp.json()
                err = body.get("error", {})
                raise UDBAPIError(
                    resp.status_code,
                    str(err.get("code", "api_error")),
                    str(err.get("message", resp.text)),
                    err.get("details"),
                )
            except ValueError as exc:
                raise UDBAPIError(resp.status_code, "http_error", resp.text) from exc
        return resp.json()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> UDBClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/healthz")

    def get_runtime_settings(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/settings")

    def list_providers(self) -> list[str]:
        return list(self._request("GET", "/api/v1/providers").get("providers", []))

    def list_providers_catalog(self) -> list[dict[str, Any]]:
        return list(self._request("GET", "/api/v1/providers/catalog").get("providers", []))

    def test_source_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/sources/test-config", json=payload, timeout=30.0)

    def create_source(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/sources", json=payload)

    def list_sources(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/sources")

    def get_source(self, source_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/sources/{source_id}")

    def delete_source(self, source_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/sources/{source_id}")

    def get_overview(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/overview")

    def test_source(self, source_id: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/sources/{source_id}/test")

    def trigger_scan(
        self, source_id: str, *, trigger: str = "manual", allow_empty_snapshot: bool = False
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/sources/{source_id}/scans",
            json={"trigger": trigger, "allow_empty_snapshot": allow_empty_snapshot},
        )

    def sync_source(self, source_id: str, *, force: bool = False) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/sources/{source_id}/sync",
            params={"force": "true" if force else "false"},
            timeout=120.0,
        )

    def list_scans(self, source_id: str) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/sources/{source_id}/scans")

    def list_snapshots(self, source_id: str) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/sources/{source_id}/snapshots")

    def activate_snapshot(self, source_id: str, snapshot_id: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/sources/{source_id}/snapshots/{snapshot_id}/activate")

    def list_objects(
        self,
        snapshot_id: str,
        *,
        search: str | None = None,
        schema_name: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if search:
            params["search"] = search
        if schema_name:
            params["schema_name"] = schema_name
        return self._request("GET", f"/api/v1/snapshots/{snapshot_id}/objects", params=params)

    def get_diff(self, base_snapshot_id: str, target_snapshot_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/snapshots/{base_snapshot_id}/diff/{target_snapshot_id}")

    def get_graph(self, snapshot_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/snapshots/{snapshot_id}/graph")

    def search(self, snapshot_id: str, query: str, *, limit: int = 25) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/snapshots/{snapshot_id}/search", params={"q": query, "limit": limit})

    def get_context(
        self, snapshot_id: str, *, model_version_id: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if model_version_id:
            params["model_version_id"] = model_version_id
        return self._request("GET", f"/api/v1/snapshots/{snapshot_id}/context", params=params)

    def import_reference_model(self, content: str, *, fmt: str = "yaml") -> dict[str, Any]:
        return self._request(
            "POST", "/api/v1/reference-models", json={"content": content, "format": fmt}
        )

    def list_reference_models(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/reference-models")

    def run_matcher(
        self,
        source_id: str,
        model_version_id: str,
        *,
        snapshot_id: str | None = None,
        min_confidence: float = 0.20,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "model_version_id": model_version_id,
            "min_confidence": min_confidence,
        }
        if snapshot_id:
            body["snapshot_id"] = snapshot_id
        return self._request("POST", f"/api/v1/sources/{source_id}/match", json=body)

    def list_review_queue(
        self,
        *,
        source_id: str | None = None,
        snapshot_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if source_id:
            params["source_id"] = source_id
        if snapshot_id:
            params["snapshot_id"] = snapshot_id
        if status:
            params["status"] = status
        return self._request("GET", "/api/v1/review-queue", params=params)

    def review_mapping(
        self,
        candidate_id: str,
        *,
        action: str,
        reviewer: str = "reviewer",
        rationale: str = "",
        new_concept_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "action": action,
            "reviewer": reviewer,
            "rationale": rationale,
        }
        if new_concept_id:
            body["new_concept_id"] = new_concept_id
        return self._request("POST", f"/api/v1/mappings/{candidate_id}/review", json=body)

    def get_ai_config(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/ai/config")

    def update_ai_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", "/api/v1/ai/config", json=payload)

    def test_ai_provider(self) -> dict[str, Any]:
        return self._request("POST", "/api/v1/ai/test")

    def list_ai_models(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/ai/models", json=payload)

    def delete_ai_connection(self, provider: str, *, remove_key: bool = False) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/api/v1/ai/connections/{provider}",
            params={"remove_key": "true" if remove_key else "false"},
        )

    def update_ai_failover(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/ai/failover", json=payload)

    def get_source_memory(self, source_id: str, *, session_id: str = "default") -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/sources/{source_id}/memory",
            params={"session_id": session_id},
        )

    def clear_source_memory(
        self, source_id: str, *, session_id: str | None = None
    ) -> dict[str, Any]:
        params = {"session_id": session_id} if session_id else {}
        return self._request("DELETE", f"/api/v1/sources/{source_id}/memory", params=params)

    def list_chats(self, source_id: str) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/sources/{source_id}/chats")

    def create_chat(self, source_id: str, *, title: str = "New Chat") -> dict[str, Any]:
        return self._request("POST", f"/api/v1/sources/{source_id}/chats", json={"title": title})

    def get_chat(self, source_id: str, session_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/sources/{source_id}/chats/{session_id}")

    def rename_chat(self, source_id: str, session_id: str, title: str) -> dict[str, Any]:
        return self._request(
            "PATCH", f"/api/v1/sources/{source_id}/chats/{session_id}", json={"title": title}
        )

    def delete_chat(self, source_id: str, session_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/sources/{source_id}/chats/{session_id}")

    def execute_readonly_sql(
        self,
        source_id: str,
        sql: str,
        *,
        max_rows: int = 50,
        snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"sql": sql, "max_rows": max_rows}
        if snapshot_id:
            body["snapshot_id"] = snapshot_id
        return self._request("POST", f"/api/v1/sources/{source_id}/sql", json=body, timeout=60.0)

    def get_mcp_info(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/mcp/info")

    def call_mcp_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v1/mcp/tools/call",
            json={"tool_name": tool_name, "arguments": arguments or {}},
            timeout=60.0,
        )

    def ask_source(
        self,
        source_id: str,
        question: str,
        *,
        snapshot_id: str | None = None,
        model_version_id: str | None = None,
        ai_summarize: bool = False,
        session_id: str = "default",
        max_rows: int | None = None,
        max_context_tables: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "question": question,
            "ai_summarize": ai_summarize,
            "session_id": session_id,
        }
        if max_rows is not None:
            body["max_rows"] = max_rows
        if max_context_tables is not None:
            body["max_context_tables"] = max_context_tables
        if snapshot_id:
            body["snapshot_id"] = snapshot_id
        if model_version_id:
            body["model_version_id"] = model_version_id
        return self._request(
            "POST",
            f"/api/v1/sources/{source_id}/ask",
            json=body,
            timeout=150.0,
        )

    # ── Multi-Project External Integrations (Admin) ──────────────────────

    def list_projects(
        self,
        *,
        status: str | None = None,
        source_id: str | None = None,
        ai_provider: str | None = None,
        key_status: str | None = None,
        search: str | None = None,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if status:
            params["status"] = status
        if source_id:
            params["source_id"] = source_id
        if ai_provider:
            params["ai_provider"] = ai_provider
        if key_status:
            params["key_status"] = key_status
        if search:
            params["search"] = search
        if include_archived:
            params["include_archived"] = "true"
        return self._request("GET", "/api/v1/projects", params=params)

    def create_project(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/v1/projects", json=payload)

    def get_project(self, project_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/projects/{project_id}")

    def update_project(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/api/v1/projects/{project_id}", json=payload)

    def change_project_status(self, project_id: str, action: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/projects/{project_id}/status", json={"action": action})

    def delete_project(self, project_id: str, *, confirm: bool = True) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/api/v1/projects/{project_id}",
            params={"confirm": "true" if confirm else "false"},
        )

    def get_project_permissions(self, project_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/projects/{project_id}/permissions")

    def update_project_permissions(self, project_id: str, tables: list[dict[str, Any]]) -> dict[str, Any]:
        return self._request(
            "PUT", f"/api/v1/projects/{project_id}/permissions", json={"tables": tables}
        )

    def upsert_project_role(
        self,
        project_id: str,
        role_name: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return self._request("PUT", f"/api/v1/projects/{project_id}/roles/{role_name}", json=payload)

    def delete_project_role(self, project_id: str, role_name: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/projects/{project_id}/roles/{role_name}")

    def update_project_ai_config(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", f"/api/v1/projects/{project_id}/ai-config", json=payload)

    def delete_project_ai_config(self, project_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/projects/{project_id}/ai-config")

    def test_project_ai_config(self, project_id: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/projects/{project_id}/ai-config/test", timeout=60.0)

    def list_project_ai_models(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/projects/{project_id}/ai-config/models", json=payload, timeout=30.0)

    def create_project_api_key(self, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/projects/{project_id}/api-keys", json=payload)

    def update_project_api_key(
        self, project_id: str, key_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request("PATCH", f"/api/v1/projects/{project_id}/api-keys/{key_id}", json=payload)

    def delete_project_api_key(self, project_id: str, key_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/v1/projects/{project_id}/api-keys/{key_id}")

    def revoke_project_api_key(self, project_id: str, key_id: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/projects/{project_id}/api-keys/{key_id}/revoke")

    def rotate_project_api_key(self, project_id: str, key_id: str) -> dict[str, Any]:
        return self._request("POST", f"/api/v1/projects/{project_id}/api-keys/{key_id}/rotate")

    def get_project_requests(self, project_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/projects/{project_id}/requests", params={"limit": limit})

    def get_project_audit(self, project_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/projects/{project_id}/audit", params={"limit": limit})

    def get_project_sessions(self, project_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._request("GET", f"/api/v1/projects/{project_id}/sessions", params={"limit": limit})

    def get_project_session_messages(
        self, project_id: str, session_id: str, *, user: str = "_shared", limit: int = 200
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/projects/{project_id}/sessions/{session_id}/messages",
            params={"user": user, "limit": limit},
        )

    def get_projects_summary(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/projects/summary")

    def test_project_chat(
        self,
        project_id: str,
        question: str,
        *,
        session_id: str = "admin_test",
        simulate_role: str | None = None,
        max_rows: int | None = None,
        max_context_tables: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"question": question, "session_id": session_id}
        if simulate_role:
            body["simulate_role"] = simulate_role
        if max_rows is not None:
            body["max_rows"] = max_rows
        if max_context_tables is not None:
            body["max_context_tables"] = max_context_tables
        return self._request(
            "POST",
            f"/api/v1/projects/{project_id}/test-chat",
            json=body,
            timeout=150.0,
        )

    def get_project_test_chat_history(
        self, project_id: str, *, session_id: str = "admin_test"
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/v1/projects/{project_id}/test-chat/history",
            params={"session_id": session_id},
        )

    def clear_project_test_chat(
        self, project_id: str, *, session_id: str = "admin_test"
    ) -> dict[str, Any]:
        return self._request(
            "DELETE",
            f"/api/v1/projects/{project_id}/test-chat/history",
            params={"session_id": session_id},
        )

    def get_integrations_overview(
        self,
        *,
        project_id: str | None = None,
        status_code: int | None = None,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if project_id:
            params["project_id"] = project_id
        if status_code is not None:
            params["status_code"] = status_code
        if error_code:
            params["error_code"] = error_code
        return self._request("GET", "/api/v1/integrations/overview", params=params)

    def test_public_api_readiness(
        self, project_id: str, *, question: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"question": question} if question else {}
        return self._request(
            "POST",
            f"/api/v1/integrations/{project_id}/test-public-api",
            json=body,
            timeout=90.0,
        )
