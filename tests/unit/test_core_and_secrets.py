"""Unit tests for core primitives and SecretRef handling."""

from __future__ import annotations

from pathlib import Path

import pytest

from rad_sdb.core.errors import SecretResolutionError
from rad_sdb.core.ids import new_id
from rad_sdb.core.secrets import DefaultSecretResolver, SecretRef


def test_prefixed_ids_are_unique() -> None:
    a = new_id("snap")
    b = new_id("snap")
    assert a.startswith("snap_")
    assert b.startswith("snap_")
    assert a != b


def test_secret_ref_env_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UDB_TEST_SECRET", "s3cr3t!")
    resolver = DefaultSecretResolver()
    assert resolver.resolve(SecretRef(uri="env://UDB_TEST_SECRET")) == "s3cr3t!"
    assert resolver.resolve(SecretRef(uri="none://")) is None

    with pytest.raises(SecretResolutionError):
        resolver.resolve(SecretRef(uri="env://DEFINITELY_MISSING_VAR_12345"))


def test_secret_ref_file_blocks_path_traversal(tmp_path: Path) -> None:
    safe_dir = tmp_path / "secrets"
    safe_dir.mkdir()
    secret_file = safe_dir / "db_pw"
    secret_file.write_text("topsecret\n", encoding="utf-8")

    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")

    resolver = DefaultSecretResolver(allowed_file_dir=safe_dir)
    assert resolver.resolve(SecretRef(uri=f"file://{secret_file.as_posix()}")) == "topsecret"

    with pytest.raises(SecretResolutionError):
        resolver.resolve(SecretRef(uri=f"file://{outside.as_posix()}"))


def test_secret_ref_rejects_unknown_scheme() -> None:
    with pytest.raises(ValueError):
        SecretRef(uri="plaintext://hunter2")
