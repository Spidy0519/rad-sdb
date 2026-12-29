"""Typed domain error hierarchy mapped cleanly to API problem responses."""

from __future__ import annotations

from typing import Any


class UDBError(Exception):
    """Base error for all UDIP domain exceptions."""

    code: str = "udb_error"
    status_code: int = 500

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, Any] = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }


class ValidationError(UDBError):
    code = "validation_error"
    status_code = 400


class NotFoundError(UDBError):
    code = "not_found"
    status_code = 404


class ConflictError(UDBError):
    code = "conflict"
    status_code = 409


class UnauthorizedError(UDBError):
    code = "unauthorized"
    status_code = 401


class CrossWorkspaceAccessError(UDBError):
    code = "cross_workspace_forbidden"
    status_code = 403


class ConnectorError(UDBError):
    code = "connector_error"
    status_code = 502


class ReadOnlyViolationError(UDBError):
    code = "read_only_violation"
    status_code = 403


class SnapshotValidationError(UDBError):
    code = "snapshot_validation_error"
    status_code = 422


class SecretResolutionError(UDBError):
    code = "secret_resolution_error"
    status_code = 500


class UnsafeSQLError(UDBError):
    code = "unsafe_sql"
    status_code = 400


# ── Project Runtime API Error Hierarchy (stable machine-readable codes) ──


class InvalidAPIKeyError(UDBError):
    code = "INVALID_API_KEY"
    status_code = 401


class ProjectPausedError(UDBError):
    code = "PROJECT_PAUSED"
    status_code = 403


class UserNotAuthorizedError(UDBError):
    code = "USER_NOT_AUTHORIZED"
    status_code = 403


class SessionNotFoundError(UDBError):
    code = "SESSION_NOT_FOUND"
    status_code = 404


class CatalogNotReadyError(UDBError):
    code = "CATALOG_NOT_READY"
    status_code = 409


class RateLimitedError(UDBError):
    code = "RATE_LIMITED"
    status_code = 429


class QueryRejectedError(UDBError):
    code = "QUERY_REJECTED"
    status_code = 422


class SourceUnavailableError(UDBError):
    code = "SOURCE_UNAVAILABLE"
    status_code = 503


class AIProviderUnavailableError(UDBError):
    code = "AI_PROVIDER_UNAVAILABLE"
    status_code = 503
