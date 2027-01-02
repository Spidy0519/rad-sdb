"""API-key-only runtime Python SDK for external apps integrating with RAD-SDB."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .client import UDBAPIError


def _sign_end_user_headers(
    *,
    user_id: str,
    role: str = "",
    signing_secret: str,
) -> dict[str, str]:
    ts = int(time.time())
    nonce = secrets.token_hex(12)
    clean_role = (role or "").strip().lower()
    canonical = f"{ts}.{nonce}.{user_id}.{clean_role}".encode()
    sig = hmac.new(signing_secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    headers = {
        "X-RAD-User-Id": user_id,
        "X-RAD-User-Timestamp": str(ts),
        "X-RAD-User-Nonce": nonce,
        "X-RAD-User-Signature": sig,
    }
    if clean_role:
        headers["X-RAD-User-Role"] = clean_role
    return headers


@dataclass(frozen=True)
class RADChatResponse:
    """Typed response from ``RADClient.chat()``."""

    answer: str
    session_id: str
    request_id: str
    user_message_id: str | None = None
    assistant_message_id: str | None = None
    sql: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[Any] = field(default_factory=list)
    row_count: int | None = None
    truncated: bool = False
    structured_output: dict[str, Any] | None = None
    trace: dict[str, Any] | None = None
    usage: dict[str, int] | None = None
    idempotent_replay: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_api_response(cls, body: dict[str, Any]) -> RADChatResponse:
        choices = body.get("choices") or []
        msg = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
        raw_rad = body.get("rad_data")
        rad_data: dict[str, Any] = raw_rad if isinstance(raw_rad, dict) else {}
        return cls(
            answer=str(msg.get("content") or ""),
            session_id=str(body.get("session_id") or ""),
            request_id=str(body.get("request_id") or ""),
            user_message_id=body.get("user_message_id"),
            assistant_message_id=body.get("assistant_message_id"),
            sql=rad_data.get("sql"),
            columns=[str(c) for c in (rad_data.get("columns") or [])],
            rows=list(rad_data.get("rows") or []),
            row_count=rad_data.get("row_count"),
            truncated=bool(rad_data.get("truncated", False)),
            structured_output=rad_data.get("structured_output")
            if isinstance(rad_data.get("structured_output"), dict)
            else None,
            trace=rad_data.get("trace") if isinstance(rad_data.get("trace"), dict) else None,
            usage=body.get("usage") if isinstance(body.get("usage"), dict) else None,
            idempotent_replay=bool(body.get("idempotent_replay", False)),
            raw=body,
        )


class RADClient:
    """Minimal API-key-only client for external apps using RAD-SDB ``/v1/*`` endpoints.

    External applications only need a project runtime API key (``rad_pk_...``) — never
    database credentials, AI provider keys, or internal workspace configuration.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        timeout: float = 120.0,
        client: httpx.Client | None = None,
    ) -> None:
        resolved_key = (api_key or os.environ.get("RAD_API_KEY") or "").strip()
        if not resolved_key:
            raise ValueError(
                "RAD-SDB project API key is required (pass api_key='rad_pk_...' or set RAD_API_KEY)."
            )
        resolved_base = (base_url or os.environ.get("RAD_API_URL") or "http://127.0.0.1:8000").rstrip("/")
        self._api_key = resolved_key
        self._base_url = resolved_base
        self._owns_client = client is None
        self._client = (
            client
            if client is not None
            else httpx.Client(base_url=resolved_base, timeout=timeout)
        )

    def _headers(
        self,
        *,
        user: str | None = None,
        role: str = "",
        signing_secret: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {"Authorization": f"Bearer {self._api_key}"}
        if signing_secret and user:
            headers.update(
                _sign_end_user_headers(user_id=user, role=role, signing_secret=signing_secret)
            )
        elif user:
            headers["X-RAD-User-Id"] = user
        if extra:
            headers.update(extra)
        return headers

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        resp = self._client.request(method, path, **kwargs)
        if resp.status_code >= 400:
            try:
                body = resp.json()
                err = body.get("error", {}) if isinstance(body, dict) else {}
                raise UDBAPIError(
                    resp.status_code,
                    str(err.get("code", "api_error")),
                    str(err.get("message", resp.text)),
                    err.get("details") if isinstance(err.get("details"), dict) else None,
                )
            except ValueError as exc:
                raise UDBAPIError(resp.status_code, "http_error", resp.text) from exc
        return resp.json()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> RADClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def project_info(self) -> dict[str, Any]:
        """Return safe metadata & output policy for the authenticated API key's project."""
        return self._request("GET", "/v1/project/me", headers=self._headers())

    def catalog_status(self) -> dict[str, Any]:
        """Return catalog readiness & allowed table count without exposing schema secrets."""
        return self._request("GET", "/v1/catalog/status", headers=self._headers())

    def create_session(
        self,
        *,
        session_id: str | None = None,
        title: str = "New conversation",
        user: str | None = None,
        role: str = "",
        signing_secret: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"title": title}
        if session_id:
            body["session_id"] = session_id
        if user and not signing_secret:
            body["user"] = user
        return self._request(
            "POST",
            "/v1/sessions",
            headers=self._headers(user=user, role=role, signing_secret=signing_secret),
            json=body,
        )

    def list_sessions(
        self,
        *,
        user: str | None = None,
        limit: int = 50,
        offset: int = 0,
        role: str = "",
        signing_secret: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if user and not signing_secret:
            params["user"] = user
        return self._request(
            "GET",
            "/v1/sessions",
            headers=self._headers(user=user, role=role, signing_secret=signing_secret),
            params=params,
        )

    def get_messages(
        self,
        session_id: str,
        *,
        user: str | None = None,
        limit: int = 200,
        offset: int = 0,
        role: str = "",
        signing_secret: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if user and not signing_secret:
            params["user"] = user
        return self._request(
            "GET",
            f"/v1/sessions/{session_id}/messages",
            headers=self._headers(user=user, role=role, signing_secret=signing_secret),
            params=params,
        )

    def rename_session(
        self,
        session_id: str,
        title: str,
        *,
        user: str | None = None,
        role: str = "",
        signing_secret: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"title": title}
        if user and not signing_secret:
            body["user"] = user
        return self._request(
            "PATCH",
            f"/v1/sessions/{session_id}",
            headers=self._headers(user=user, role=role, signing_secret=signing_secret),
            json=body,
        )

    def delete_session(
        self,
        session_id: str,
        *,
        user: str | None = None,
        role: str = "",
        signing_secret: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if user and not signing_secret:
            params["user"] = user
        return self._request(
            "DELETE",
            f"/v1/sessions/{session_id}",
            headers=self._headers(user=user, role=role, signing_secret=signing_secret),
            params=params,
        )

    def chat(
        self,
        message: str,
        *,
        session_id: str | None = None,
        user: str | None = None,
        idempotency_key: str | None = None,
        role: str = "",
        signing_secret: str | None = None,
    ) -> RADChatResponse:
        """Send one message to RAD-SDB; server manages metadata, AI, SQL, and follow-up memory."""
        clean_msg = (message or "").strip()
        if not clean_msg:
            raise ValueError("message must not be empty.")
        body: dict[str, Any] = {
            "messages": [{"role": "user", "content": clean_msg}],
        }
        if session_id:
            body["session_id"] = session_id
        if user and not signing_secret:
            body["user"] = user
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        extra = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        raw = self._request(
            "POST",
            "/v1/chat/completions",
            headers=self._headers(
                user=user, role=role, signing_secret=signing_secret, extra=extra
            ),
            json=body,
        )
        return RADChatResponse.from_api_response(raw)
