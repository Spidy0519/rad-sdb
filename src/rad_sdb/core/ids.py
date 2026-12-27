"""Prefixed, sortable identifier generation."""

from __future__ import annotations

import time
import uuid


def new_id(prefix: str) -> str:
    """Generate a unique prefixed ID: ``<prefix>_<timestamp_hex><random_hex>``."""
    clean = prefix.strip().rstrip("_").lower()
    if not clean:
        raise ValueError("ID prefix must be non-empty.")
    ts_ms = int(time.time() * 1000)
    rand = uuid.uuid4().hex[:12]
    return f"{clean}_{ts_ms:011x}{rand}"
