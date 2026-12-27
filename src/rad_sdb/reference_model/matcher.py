"""Deterministic scoped candidate matcher with separate evidence records."""

from __future__ import annotations

import fnmatch
from collections import defaultdict

from rad_sdb.core.ids import new_id
from rad_sdb.metadata.models import CatalogSnapshot, ColumnDef, ObjectType, SchemaObject

from .models import (
    ConceptDef,
    MappingCandidate,
    MappingEvidence,
    MappingStatus,
    ReferenceModelVersion,
)


def _match_any_pattern(value: str, patterns: tuple[str, ...]) -> str | None:
    low = value.lower()
    for pat in patterns:
        if fnmatch.fnmatchcase(low, pat.lower()):
            return pat
    return None


def _evaluate_column(
    obj: SchemaObject,
    col: ColumnDef,
    concept: ConceptDef,
    candidate_id: str,
) -> tuple[float, list[MappingEvidence], bool]:
    """Return ``(confidence, evidence_list, excluded_by_negative_scope)``."""
    score = 0.0
    evidence: list[MappingEvidence] = []
    excluded = False

    col_low = col.name.lower()
    tbl_low = obj.name.lower()
    aliases_low = {a.lower() for a in concept.aliases} | {concept.id.lower()}

    for scope in concept.scopes:
        neg_hit = _match_any_pattern(tbl_low, scope.negative_table_patterns)
        if neg_hit:
            excluded = True
            evidence.append(
                MappingEvidence(
                    id=new_id("ev"),
                    candidate_id=candidate_id,
                    rule_name="negative_table_scope",
                    signal_type="scope_negative",
                    weight=-1.0,
                    detail=f"Table '{obj.name}' excluded by negative pattern '{neg_hit}'.",
                )
            )
            break

        tbl_hit = _match_any_pattern(tbl_low, scope.table_patterns) if scope.table_patterns else "*"
        col_exact = col_low in {c.lower() for c in scope.column_names}
        col_pat = _match_any_pattern(col_low, scope.column_patterns) if scope.column_patterns else None

        if tbl_hit and (col_exact or col_pat):
            weight = 0.65 if col_exact else 0.50
            score += weight
            evidence.append(
                MappingEvidence(
                    id=new_id("ev"),
                    candidate_id=candidate_id,
                    rule_name="scoped_rule_match",
                    signal_type="scope_exact" if col_exact else "scope_pattern",
                    weight=weight,
                    detail=(
                        f"Table '{obj.name}' matched scope '{tbl_hit}' and column "
                        f"'{col.name}' matched {'exact name' if col_exact else f'pattern {col_pat}'}."
                    ),
                )
            )

    if excluded:
        return 0.0, evidence, True

    if col_low in aliases_low:
        score += 0.20
        evidence.append(
            MappingEvidence(
                id=new_id("ev"),
                candidate_id=candidate_id,
                rule_name="alias_exact_match",
                signal_type="alias",
                weight=0.20,
                detail=f"Column '{col.name}' matches concept alias/id for '{concept.id}'.",
            )
        )
    elif any(alias in col_low for alias in aliases_low if len(alias) >= 4):
        score += 0.10
        evidence.append(
            MappingEvidence(
                id=new_id("ev"),
                candidate_id=candidate_id,
                rule_name="alias_substring_match",
                signal_type="name_similarity",
                weight=0.10,
                detail=f"Column '{col.name}' contains an alias token for '{concept.id}'.",
            )
        )

    if score > 0.0 and concept.allowed_types:
        allowed_low = {t.lower() for t in concept.allowed_types}
        if col.normalized_type.lower() in allowed_low:
            score += 0.15
            evidence.append(
                MappingEvidence(
                    id=new_id("ev"),
                    candidate_id=candidate_id,
                    rule_name="data_type_compatible",
                    signal_type="type_match",
                    weight=0.15,
                    detail=(
                        f"Normalized type '{col.normalized_type}' is allowed for "
                        f"concept '{concept.id}'."
                    ),
                )
            )
        else:
            score -= 0.25
            evidence.append(
                MappingEvidence(
                    id=new_id("ev"),
                    candidate_id=candidate_id,
                    rule_name="data_type_mismatch",
                    signal_type="type_mismatch",
                    weight=-0.25,
                    detail=(
                        f"Normalized type '{col.normalized_type}' is NOT in allowed types "
                        f"{sorted(allowed_low)} for '{concept.id}'."
                    ),
                )
            )

    bounded = round(max(0.0, min(1.0, score)), 4)
    return bounded, evidence, False


def match_snapshot(
    snapshot: CatalogSnapshot,
    model: ReferenceModelVersion,
    *,
    min_confidence: float = 0.20,
    include_views: bool = False,
) -> list[MappingCandidate]:
    """Generate semantic mapping candidates with separate evidence records.

    Suggestions remain ``CANDIDATE`` or ``NEEDS_REVIEW`` — NEVER silently promoted
    to ``APPROVED`` (Fixed Decision #5). Competing concepts on the same column are
    explicitly flagged ``NEEDS_REVIEW``.
    """
    candidates_by_col: dict[tuple[str, str, str], list[MappingCandidate]] = defaultdict(list)

    for obj in snapshot.objects:
        if obj.object_type != ObjectType.TABLE and not include_views:
            continue
        for col in obj.columns:
            col_key = (obj.schema_name, obj.name, col.name)
            for concept in model.concepts:
                cand_id = new_id("cand")
                conf, ev_list, excluded = _evaluate_column(obj, col, concept, cand_id)
                if excluded or conf < min_confidence or not ev_list:
                    continue
                candidates_by_col[col_key].append(
                    MappingCandidate(
                        id=cand_id,
                        workspace_id=snapshot.workspace_id,
                        source_id=snapshot.source_id,
                        snapshot_id=snapshot.id,
                        reference_model_version_id=model.id,
                        schema_name=obj.schema_name,
                        object_name=obj.name,
                        column_name=col.name,
                        column_id=col.id,
                        column_hash=col.content_hash,
                        concept_id=concept.id,
                        concept_name=concept.name,
                        confidence=conf,
                        status=MappingStatus.CANDIDATE,
                        evidence=tuple(ev_list),
                    )
                )

    final: list[MappingCandidate] = []
    for _col_key, cands in sorted(candidates_by_col.items()):
        cands.sort(key=lambda c: c.confidence, reverse=True)
        ambiguous = len(cands) > 1 and (cands[0].confidence - cands[1].confidence) < 0.25
        for cand in cands:
            if ambiguous:
                final.append(
                    cand.model_copy(
                        update={
                            "status": MappingStatus.NEEDS_REVIEW,
                            "review_reason": (
                                "Ambiguous match: multiple concepts compete on this column."
                            ),
                        }
                    )
                )
            elif cand.confidence < 0.85:
                final.append(
                    cand.model_copy(
                        update={
                            "status": MappingStatus.NEEDS_REVIEW,
                            "review_reason": (
                                f"Confidence {cand.confidence:.2f} below high-certainty threshold; "
                                "requires human confirmation."
                            ),
                        }
                    )
                )
            else:
                final.append(
                    cand.model_copy(
                        update={
                            "status": MappingStatus.NEEDS_REVIEW,
                            "review_reason": "Awaiting reviewer approval before treating as fact.",
                        }
                    )
                )
    return final
