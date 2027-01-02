"""Project runtime API key generation, verification, rate limiting, and end-user trust."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import Header, Request

from rad_sdb.core.errors import (
    InvalidAPIKeyError,
    ProjectPausedError,
    RateLimitedError,
    UserNotAuthorizedError,
)
from rad_sdb.core.vault import SecretVault

KEY_HEADER_PREFIX = "rad_pk_"
_MAX_CLOCK_SKEW_SECONDS = 300
_NONCE_TTL_SECONDS = 600


def resolve_api_key_pepper(configured_pepper: str, vault: SecretVault) -> bytes:
    """Return HMAC pepper from env config or persistent SecretVault entry."""
    if configured_pepper and configured_pepper.strip():
        return configured_pepper.strip().encode("utf-8")
    existing = vault.get_secret("rad:api_key_pepper")
    if existing:
        return existing.encode("utf-8")
    generated = secrets.token_urlsafe(32)
    vault.set_secret("rad:api_key_pepper", generated)
    return generated.encode("utf-8")


def hash_api_key(raw_key: str, pepper: bytes) -> str:
    """Compute keyed HMAC-SHA256 verifier for a high-entropy project API key."""
    return hmac.new(pepper, raw_key.encode("utf-8"), hashlib.sha256).hexdigest()


def generate_project_api_key(pepper: bytes) -> tuple[str, str, str]:
    """Generate ``(raw_key, key_prefix, key_hash)``. Show ``raw_key`` only once."""
    prefix_token = secrets.token_hex(6)  # 12 hex chars
    secret_part = secrets.token_urlsafe(32)  # ~256 bits entropy
    key_prefix = f"{KEY_HEADER_PREFIX}{prefix_token}"
    raw_key = f"{key_prefix}_{secret_part}"
    return raw_key, key_prefix, hash_api_key(raw_key, pepper)


def extract_key_prefix(raw_key: str) -> str | None:
    if not raw_key or not raw_key.startswith(KEY_HEADER_PREFIX):
        return None
    parts = raw_key.split("_", 3)
    # Expected: ["rad", "pk", "<hex>", "<secret>"]
    if len(parts) < 4 or not parts[2] or not parts[3]:
        return None
    return f"{parts[0]}_{parts[1]}_{parts[2]}"


def verify_api_key(raw_key: str, expected_hash: str, pepper: bytes) -> bool:
    computed = hash_api_key(raw_key, pepper)
    return hmac.compare_digest(computed, expected_hash)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class ProjectRateLimiter:
    """Thread-safe sliding-window rate limiter keyed by API key, project, and user."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def check_and_consume(self, bucket_key: str, limit_per_minute: int) -> tuple[bool, int]:
        limit = max(1, int(limit_per_minute))
        now = time.monotonic()
        cutoff = now - 60.0
        with self._lock:
            dq = self._buckets[bucket_key]
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry_after = max(1, int(60.0 - (now - dq[0])) + 1)
                return False, retry_after
            dq.append(now)
            return True, 0

    def enforce(self, *, project_id: str, api_key_id: str, rpm: int, external_user_id: str | None = None) -> None:
        ok, retry = self.check_and_consume(f"key:{api_key_id}", rpm)
        if not ok:
            raise RateLimitedError(
                "API key rate limit exceeded.",
                details={"retry_after": retry, "scope": "api_key"},
            )
        ok, retry = self.check_and_consume(f"proj:{project_id}", rpm)
        if not ok:
            raise RateLimitedError(
                "Project rate limit exceeded.",
                details={"retry_after": retry, "scope": "project"},
            )
        if external_user_id and external_user_id != "_shared":
            ok, retry = self.check_and_consume(f"usr:{project_id}:{external_user_id}", rpm)
            if not ok:
                raise RateLimitedError(
                    "End-user rate limit exceeded.",
                    details={"retry_after": retry, "scope": "user"},
                )


class ReplayNonceCache:
    """In-memory replay protection for ``signed_hmac`` end-user assertions."""

    def __init__(self, ttl_seconds: int = _NONCE_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}

    def accept(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if len(self._seen) > 10_000:
                expired = [k for k, exp in self._seen.items() if exp <= now]
                for k in expired:
                    self._seen.pop(k, None)
            if key in self._seen and self._seen[key] > now:
                return False
            self._seen[key] = now + self._ttl
            return True


def sign_user_assertion(
    signing_secret: str,
    *,
    user_id: str,
    role: str = "",
    timestamp: int,
    nonce: str,
) -> str:
    """Helper used by tests and documented in customer integration examples."""
    canonical = f"{timestamp}.{nonce}.{user_id}.{role}".encode()
    return hmac.new(signing_secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class ProjectPrincipal:
    project_id: str
    workspace_id: str
    api_key_id: str
    key_prefix: str
    scopes: frozenset[str]
    rate_limit_rpm: int
    project: dict[str, Any]
    external_user_id: str = "_shared"
    external_role: str | None = None


def verify_end_user_identity(
    *,
    project: dict[str, Any],
    signing_secret: str | None,
    nonce_cache: ReplayNonceCache,
    header_user_id: str | None,
    header_role: str | None,
    header_timestamp: str | None,
    header_nonce: str | None,
    header_signature: str | None,
) -> tuple[str, str | None]:
    """Validate end-user identity based on ``project['trust_mode']``."""
    trust_mode = str(project.get("trust_mode") or "shared_project")
    if trust_mode == "shared_project":
        # Shared-access mode: never trust caller-provided role for authorization!
        safe_user = (header_user_id or "_shared").strip()[:200] or "_shared"
        return safe_user, None

    if trust_mode == "signed_hmac":
        if not signing_secret:
            raise UserNotAuthorizedError(
                "Project end-user signing secret is not configured."
            )
        if not (header_user_id and header_timestamp and header_nonce and header_signature):
            raise UserNotAuthorizedError(
                "Signed end-user identity headers are required for this project."
            )
        try:
            ts = int(header_timestamp.strip())
        except ValueError as exc:
            raise UserNotAuthorizedError("Invalid X-RAD-User-Timestamp header.") from exc
        now_ts = int(time.time())
        if abs(now_ts - ts) > _MAX_CLOCK_SKEW_SECONDS:
            raise UserNotAuthorizedError("Signed end-user identity timestamp expired.")
        uid = header_user_id.strip()[:200]
        role = (header_role or "").strip().lower()[:100]
        nonce = header_nonce.strip()[:128]
        expected_sig = sign_user_assertion(
            signing_secret, user_id=uid, role=role, timestamp=ts, nonce=nonce
        )
        if not hmac.compare_digest(expected_sig, header_signature.strip().lower()):
            raise UserNotAuthorizedError("Invalid X-RAD-User-Signature.")
        if not nonce_cache.accept(f"{project['id']}:{nonce}"):
            raise UserNotAuthorizedError("Replayed end-user identity nonce rejected.")
        return uid, (role or None)

    raise UserNotAuthorizedError(f"Unsupported project trust_mode '{trust_mode}'.")


def authenticate_project_key(
    request: Request,
    *,
    authorization: str | None,
    required_scope: str = "chat",
    skip_user_identity: bool = False,
    header_user_id: str | None = None,
    header_role: str | None = None,
    header_timestamp: str | None = None,
    header_nonce: str | None = None,
    header_signature: str | None = None,
) -> ProjectPrincipal:
    """Resolve the authenticated project strictly from the bearer API key.

    ALWAYS requires a valid ``rad_pk_...`` key — never falls back to local no-auth.
    """
    key_repo = request.app.state.project_keys
    proj_repo = request.app.state.projects
    pepper: bytes = request.app.state.api_key_pepper
    limiter: ProjectRateLimiter = request.app.state.project_rate_limiter
    vault: SecretVault = request.app.state.secret_vault
    nonce_cache: ReplayNonceCache = request.app.state.user_nonce_cache
    client_host = (request.client.host if request.client else "unknown") or "unknown"
    ip_auth_limit = int(request.app.state.settings.api_rate_limit_per_minute or 240)

    def _reject_invalid_key(msg: str) -> None:
        ok_ip, retry_ip = limiter.check_and_consume(f"authfail:{client_host}", ip_auth_limit)
        if not ok_ip:
            raise RateLimitedError(
                "Too many invalid authentication attempts.",
                details={"retry_after": retry_ip, "scope": "ip_auth"},
            )
        raise InvalidAPIKeyError(msg)

    if not authorization or not authorization.lower().startswith("bearer "):
        _reject_invalid_key("Missing or malformed Bearer Authorization header.")
    assert authorization is not None
    raw_key = authorization.split(" ", 1)[1].strip()
    prefix = extract_key_prefix(raw_key)
    if prefix is None:
        if raw_key.startswith(KEY_HEADER_PREFIX) and len(raw_key.split("_")) == 3:
            _reject_invalid_key(
                "Invalid project API key format: that is a key prefix only (not the full secret). "
                "In RAD-SDB → Projects → API Keys, click 'Rotate (Show Full Key)' and copy the full "
                "rad_pk_<prefix>_<secret> key from the banner."
            )
        _reject_invalid_key("Invalid project API key format.")
    assert prefix is not None

    key_row = key_repo.get_by_prefix_raw(prefix)
    if key_row is None:
        _reject_invalid_key("Invalid project API key.")
    assert key_row is not None
    if not verify_api_key(raw_key, key_row.key_hash, pepper):
        _reject_invalid_key("Invalid project API key.")
    if key_row.revoked_at is not None:
        _reject_invalid_key("Project API key has been revoked.")
    exp = _as_utc(key_row.expires_at)
    if exp is not None and exp <= datetime.now(UTC):
        _reject_invalid_key("Project API key has expired.")

    scopes = frozenset(str(s).lower() for s in (key_row.scopes_json or []))
    if required_scope and required_scope.lower() not in scopes and "*" not in scopes:
        raise UserNotAuthorizedError(
            f"API key lacks required scope '{required_scope}'."
        )

    project = proj_repo.get(key_row.project_id)
    if project is None or project["status"] == "deleted":
        raise InvalidAPIKeyError("Project associated with API key no longer exists.")
    if project["status"] != "active":
        raise ProjectPausedError(
            f"Project is currently '{project['status']}' and does not accept runtime requests."
        )

    if skip_user_identity:
        ext_user_id, ext_role = "_service", None
    else:
        signing_secret: str | None = None
        if project.get("trust_mode") == "signed_hmac":
            row = proj_repo.get_row(project["id"])
            if row is not None and row.user_signing_secret_vault_key:
                signing_secret = vault.get_secret(row.user_signing_secret_vault_key)

        ext_user_id, ext_role = verify_end_user_identity(
            project=project,
            signing_secret=signing_secret,
            nonce_cache=nonce_cache,
            header_user_id=header_user_id,
            header_role=header_role,
            header_timestamp=header_timestamp,
            header_nonce=header_nonce,
            header_signature=header_signature,
        )

    rpm = int(key_row.rate_limit_rpm or project["rate_limit_rpm"] or request.app.state.settings.project_default_rpm)
    limiter.enforce(
        project_id=project["id"],
        api_key_id=key_row.id,
        rpm=rpm,
        external_user_id=ext_user_id if project.get("trust_mode") == "signed_hmac" else None,
    )
    key_repo.mark_used(key_row.id)

    return ProjectPrincipal(
        project_id=project["id"],
        workspace_id=project["workspace_id"],
        api_key_id=key_row.id,
        key_prefix=key_row.key_prefix,
        scopes=scopes,
        rate_limit_rpm=rpm,
        project=project,
        external_user_id=ext_user_id,
        external_role=ext_role,
    )


def get_project_principal(
    request: Request,
    authorization: str | None = Header(default=None),
    x_rad_user_id: str | None = Header(default=None),
    x_rad_user_role: str | None = Header(default=None),
    x_rad_user_timestamp: str | None = Header(default=None),
    x_rad_user_nonce: str | None = Header(default=None),
    x_rad_user_signature: str | None = Header(default=None),
) -> ProjectPrincipal:
    return authenticate_project_key(
        request,
        authorization=authorization,
        required_scope="chat",
        header_user_id=x_rad_user_id,
        header_role=x_rad_user_role,
        header_timestamp=x_rad_user_timestamp,
        header_nonce=x_rad_user_nonce,
        header_signature=x_rad_user_signature,
    )


def get_project_read_principal(
    request: Request,
    authorization: str | None = Header(default=None),
) -> ProjectPrincipal:
    """For non-chat read-only runtime endpoints (e.g. ``/v1/project/me``, ``/v1/catalog/status``)."""
    return authenticate_project_key(
        request,
        authorization=authorization,
        required_scope="chat",
        skip_user_identity=True,
    )


def get_project_session_principal(
    request: Request,
    authorization: str | None = Header(default=None),
    x_rad_user_id: str | None = Header(default=None),
    x_rad_user_role: str | None = Header(default=None),
    x_rad_user_timestamp: str | None = Header(default=None),
    x_rad_user_nonce: str | None = Header(default=None),
    x_rad_user_signature: str | None = Header(default=None),
) -> ProjectPrincipal:
    """For ``/v1/sessions*`` endpoints: strictly enforces user identity in ``signed_hmac`` mode."""
    return authenticate_project_key(
        request,
        authorization=authorization,
        required_scope="chat",
        header_user_id=x_rad_user_id,
        header_role=x_rad_user_role,
        header_timestamp=x_rad_user_timestamp,
        header_nonce=x_rad_user_nonce,
        header_signature=x_rad_user_signature,
    )
