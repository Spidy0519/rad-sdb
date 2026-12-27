"""Portable catalog search across tables, columns, and approved business meanings."""

from __future__ import annotations

from pydantic import BaseModel

from rad_sdb.metadata.models import CatalogSnapshot
from rad_sdb.reference_model.models import MappingCandidate, MappingStatus


class SearchHit(BaseModel, frozen=True):
    entity_type: str  # table | view | column | concept
    schema_name: str
    object_name: str
    column_name: str | None = None
    concept_id: str | None = None
    detail: str = ""
    score: float = 0.0


def search_catalog(
    snapshot: CatalogSnapshot,
    query: str,
    *,
    mappings: list[MappingCandidate] | None = None,
    limit: int = 25,
) -> list[SearchHit]:
    """Deterministic keyword/token search over a pinned snapshot + approved mappings."""
    q = query.strip().lower()
    if not q:
        return []
    hits: list[SearchHit] = []

    approved_by_col: dict[tuple[str, str, str], list[MappingCandidate]] = {}
    for m in mappings or []:
        if m.status == MappingStatus.APPROVED:
            approved_by_col.setdefault((m.schema_name, m.object_name, m.column_name), []).append(m)

    for obj in snapshot.objects:
        if q in obj.name.lower() or (obj.comment and q in obj.comment.lower()):
            score = 1.0 if obj.name.lower() == q else 0.75
            hits.append(
                SearchHit(
                    entity_type=obj.object_type.value,
                    schema_name=obj.schema_name,
                    object_name=obj.name,
                    detail=obj.comment or f"{len(obj.columns)} columns",
                    score=score,
                )
            )
        for col in obj.columns:
            if q in col.name.lower() or (col.comment and q in col.comment.lower()):
                score = 0.95 if col.name.lower() == q else 0.65
                hits.append(
                    SearchHit(
                        entity_type="column",
                        schema_name=obj.schema_name,
                        object_name=obj.name,
                        column_name=col.name,
                        detail=f"{col.data_type}",
                        score=score,
                    )
                )
            for m in approved_by_col.get((obj.schema_name, obj.name, col.name), []):
                if q in m.concept_id.lower() or q in m.concept_name.lower():
                    hits.append(
                        SearchHit(
                            entity_type="concept",
                            schema_name=obj.schema_name,
                            object_name=obj.name,
                            column_name=col.name,
                            concept_id=m.concept_id,
                            detail=f"Approved meaning: {m.concept_name}",
                            score=0.90,
                        )
                    )

    hits.sort(key=lambda h: (-h.score, h.schema_name, h.object_name, h.column_name or ""))
    return hits[:limit]
