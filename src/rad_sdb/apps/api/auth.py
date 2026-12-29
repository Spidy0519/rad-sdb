"""Authentication and workspace-scoping helpers for the FastAPI API."""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass

from fastapi import Header, Request

from rad_sdb.core.errors import CrossWorkspaceAccessError, UnauthorizedError


@dataclass(frozen=True)
class Principal:
    user_id: str
    workspace_ids: frozenset[str]
    roles: frozenset[str]


def parse_token_map(raw_json: str) -> dict[str, Principal]:
    """Parse ``UDB_API_TOKENS`` JSON mapping ``token -> {user_id, workspace_ids, roles}``."""
    if not raw_json.strip():
        return {}
    data = json.loads(raw_json)
    result: dict[str, Principal] = {}
    for token, info in data.items():
        result[token] = Principal(
            user_id=str(info.get("user_id", "api_user")),
            workspace_ids=frozenset(info.get("workspace_ids", ())),
            roles=frozenset(info.get("roles", ("admin",))),
        )
    return result


def authenticate_token(token_map: dict[str, Principal], token: str) -> Principal | None:
    """Lookup bearer token using constant-time comparison across all configured tokens."""
    if not token:
        return None
    matched: Principal | None = None
    for candidate, principal in token_map.items():
        if hmac.compare_digest(candidate, token):
            matched = principal
    return matched


def get_principal(
    request: Request,
    authorization: str | None = Header(default=None),
) -> Principal:
    """Resolve authenticated principal from bearer token.

    When no tokens are configured, access is allowed ONLY in explicit local dev/test
    mode (``environment != 'prod'`` and ``allow_local_no_auth=True``).
    """
    token_map: dict[str, Principal] = request.app.state.token_map
    settings = request.app.state.settings
    if not token_map:
        if authorization and authorization.lower().startswith("bearer "):
            maybe_key = authorization.split(" ", 1)[1].strip()
            if maybe_key.startswith("rad_pk_"):
                raise UnauthorizedError(
                    "Project runtime API keys cannot access administrative endpoints."
                )
        if settings.environment.lower() == "prod" or not settings.allow_local_no_auth:
            raise UnauthorizedError(
                "API authentication is required (configure UDB_API_TOKENS or set UDB_ALLOW_LOCAL_NO_AUTH=true for local dev)."
            )
        default_ws = settings.default_workspace_id
        return Principal(
            user_id="local_dev",
            workspace_ids=frozenset({default_ws}),
            roles=frozenset({"admin"}),
        )

    if not authorization or not authorization.lower().startswith("bearer "):
        raise UnauthorizedError("Missing or malformed Bearer Authorization header.")
    token = authorization.split(" ", 1)[1].strip()
    if token.startswith("rad_pk_"):
        raise UnauthorizedError(
            "Project runtime API keys cannot access administrative endpoints."
        )
    principal = authenticate_token(token_map, token)
    if principal is None:
        raise UnauthorizedError("Invalid API token.")
    return principal


def enforce_workspace_access(principal: Principal, workspace_id: str) -> str:
    """Raise ``CrossWorkspaceAccessError`` when principal lacks access to ``workspace_id``."""
    if "*" in principal.workspace_ids or workspace_id in principal.workspace_ids:
        return workspace_id
    raise CrossWorkspaceAccessError(
        "Principal does not have access to this workspace.",
        details={"workspace_id": workspace_id},
    )
