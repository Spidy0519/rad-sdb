"""YAML/JSON loader and validator for Reference Model definitions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from rad_sdb.core.errors import ValidationError
from rad_sdb.core.ids import new_id
from rad_sdb.metadata.hashing import canonical_hash

from .models import ReferenceModelDoc, ReferenceModelVersion


def load_reference_model_text(content: str, *, fmt: str = "yaml") -> ReferenceModelDoc:
    """Parse and validate a Reference Model YAML or JSON string."""
    try:
        raw: Any = json.loads(content) if fmt.lower() == "json" else yaml.safe_load(content)
    except Exception as exc:
        raise ValidationError(f"Failed to parse Reference Model ({fmt}): {exc}") from exc

    if not isinstance(raw, dict):
        raise ValidationError("Reference Model document must be a mapping/object.")
    try:
        doc = ReferenceModelDoc.model_validate(raw)
    except Exception as exc:
        raise ValidationError(f"Invalid Reference Model schema: {exc}") from exc

    ids = [c.id for c in doc.concepts]
    if len(ids) != len(set(ids)):
        raise ValidationError("Reference Model contains duplicate concept IDs.")
    return doc


def load_reference_model_file(path: str | Path) -> ReferenceModelDoc:
    file_path = Path(path)
    if not file_path.is_file():
        raise ValidationError(f"Reference Model file not found: {file_path}")
    fmt = "json" if file_path.suffix.lower() == ".json" else "yaml"
    return load_reference_model_text(file_path.read_text(encoding="utf-8"), fmt=fmt)


def build_model_version(workspace_id: str, doc: ReferenceModelDoc) -> ReferenceModelVersion:
    """Create a versioned, content-hashed Reference Model ready for persistence."""
    content_hash = canonical_hash(doc.model_dump(mode="json"))
    return ReferenceModelVersion(
        id=new_id("rmv"),
        workspace_id=workspace_id,
        model_id=doc.model_id,
        version=doc.version,
        domain=doc.domain,
        description=doc.description,
        content_hash=content_hash,
        concepts=doc.concepts,
    )
