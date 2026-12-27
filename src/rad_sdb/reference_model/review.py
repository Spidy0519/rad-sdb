"""Human review queue actions and cross-snapshot mapping revalidation."""

from __future__ import annotations

from rad_sdb.core.errors import NotFoundError, ValidationError
from rad_sdb.core.ids import new_id
from rad_sdb.metadata.models import CatalogSnapshot

from .models import (
    MappingCandidate,
    MappingStatus,
    ReferenceModelRepository,
    ReviewAction,
    ReviewDecision,
)


def apply_review_decision(
    *,
    repo: ReferenceModelRepository,
    workspace_id: str,
    candidate_id: str,
    reviewer: str,
    action: ReviewAction,
    rationale: str = "",
    new_concept_id: str | None = None,
) -> tuple[MappingCandidate, ReviewDecision]:
    """Approve, reject, or reassign a semantic mapping candidate with audit trail."""
    cand = repo.get_candidate(workspace_id, candidate_id)
    if cand is None:
        raise NotFoundError("Mapping candidate not found.", details={"candidate_id": candidate_id})

    if action == ReviewAction.APPROVE:
        updated = cand.model_copy(
            update={"status": MappingStatus.APPROVED, "review_reason": rationale or "Approved"}
        )
    elif action == ReviewAction.REJECT:
        updated = cand.model_copy(
            update={"status": MappingStatus.REJECTED, "review_reason": rationale or "Rejected"}
        )
    elif action == ReviewAction.REASSIGN:
        if not new_concept_id:
            raise ValidationError("new_concept_id is required when action is 'reassign'.")
        model_ver = repo.get_version(workspace_id, cand.reference_model_version_id)
        concept_name = new_concept_id
        if model_ver:
            matched = next((c for c in model_ver.concepts if c.id == new_concept_id), None)
            if matched is None:
                raise ValidationError(
                    f"Concept '{new_concept_id}' does not exist in Reference Model version."
                )
            concept_name = matched.name
        updated = cand.model_copy(
            update={
                "concept_id": new_concept_id,
                "concept_name": concept_name,
                "status": MappingStatus.APPROVED,
                "review_reason": rationale or f"Reassigned to {new_concept_id}",
            }
        )
    else:
        raise ValidationError(f"Unsupported review action: {action}")

    saved_cand = repo.update_candidate(updated)
    decision = repo.add_review_decision(
        ReviewDecision(
            id=new_id("rev"),
            workspace_id=workspace_id,
            candidate_id=candidate_id,
            reviewer=reviewer,
            action=action,
            new_concept_id=new_concept_id,
            rationale=rationale,
        )
    )
    return saved_cand, decision


def revalidate_mappings_for_snapshot(
    *,
    repo: ReferenceModelRepository,
    workspace_id: str,
    source_id: str,
    new_snapshot: CatalogSnapshot,
) -> list[MappingCandidate]:
    """Check existing APPROVED mappings against a new snapshot's column hashes.

    Changed or removed columns are marked ``STALE`` so downstream intelligence
    never silently trusts outdated semantics.
    """
    col_hash_index: dict[tuple[str, str, str], str] = {}
    for obj in new_snapshot.objects:
        for col in obj.columns:
            col_hash_index[(obj.schema_name, obj.name, col.name)] = col.content_hash

    approved = repo.list_candidates(
        workspace_id, source_id=source_id, status=MappingStatus.APPROVED, limit=1000
    )
    stale_updated: list[MappingCandidate] = []
    for cand in approved:
        key = (cand.schema_name, cand.object_name, cand.column_name)
        new_hash = col_hash_index.get(key)
        if new_hash is None:
            updated = cand.model_copy(
                update={
                    "status": MappingStatus.STALE,
                    "review_reason": f"Column removed in snapshot v{new_snapshot.version_number}.",
                }
            )
            stale_updated.append(repo.update_candidate(updated))
        elif new_hash != cand.column_hash:
            updated = cand.model_copy(
                update={
                    "status": MappingStatus.STALE,
                    "review_reason": (
                        f"Column definition changed in snapshot v{new_snapshot.version_number}; "
                        "revalidation required."
                    ),
                }
            )
            stale_updated.append(repo.update_candidate(updated))
    return stale_updated
