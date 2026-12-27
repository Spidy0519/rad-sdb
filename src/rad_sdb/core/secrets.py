"""Secret references so plaintext passwords are never stored in metadata DB."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

from .errors import SecretResolutionError

ALLOWED_SCHEMES = frozenset({"env", "file", "none"})


class SecretRef(BaseModel, frozen=True):
    """Pointer to a secret stored outside the metadata catalog.

    Supported URIs:
      - ``env://VAR_NAME`` — reads ``os.environ["VAR_NAME"]``
      - ``file://relative/or/abs/path`` — reads secret file under allowed base dir
      - ``none://`` — no password required (e.g. local SQLite)
    """

    uri: str = Field(default="none://")

    @field_validator("uri")
    @classmethod
    def validate_uri(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in ALLOWED_SCHEMES:
            allowed = ", ".join(sorted(ALLOWED_SCHEMES))
            raise ValueError(f"Unsupported secret ref scheme '{parsed.scheme}'. Allowed: {allowed}")
        if parsed.scheme == "env" and not parsed.netloc:
            raise ValueError("env:// secret reference must specify an environment variable name.")
        return value


class SecretResolver(Protocol):
    """Resolves a SecretRef at connection time without logging or persisting its value."""

    def resolve(self, ref: SecretRef) -> str | None: ...


class DefaultSecretResolver:
    """Resolves ``env://``, ``file://``, and ``none://`` secret references."""

    def __init__(self, allowed_file_dir: str | Path | None = None) -> None:
        self._allowed_file_dir = Path(allowed_file_dir).resolve() if allowed_file_dir else None

    def resolve(self, ref: SecretRef) -> str | None:
        parsed = urlparse(ref.uri)
        if parsed.scheme == "none":
            return None
        if parsed.scheme == "env":
            var_name = parsed.netloc
            if var_name not in os.environ:
                raise SecretResolutionError(
                    f"Environment variable referenced by secret ref is not set: {var_name}",
                    details={"scheme": "env", "key": var_name},
                )
            return os.environ[var_name]
        if parsed.scheme == "file":
            if self._allowed_file_dir is None:
                raise SecretResolutionError(
                    "file:// secret references are disabled unless allowed_file_dir is configured.",
                    details={"scheme": "file"},
                )
            raw_path = f"{parsed.netloc}{parsed.path}"
            target = Path(raw_path).resolve()
            try:
                target.relative_to(self._allowed_file_dir)
            except ValueError as exc:
                raise SecretResolutionError(
                    "Secret file path escapes allowed secret directory.",
                    details={"scheme": "file"},
                ) from exc
            if not target.is_file():
                raise SecretResolutionError(
                    "Secret file referenced by secret ref does not exist.",
                    details={"scheme": "file"},
                )
            return target.read_text(encoding="utf-8").strip()
        raise SecretResolutionError(f"Unsupported secret ref scheme: {parsed.scheme}")
