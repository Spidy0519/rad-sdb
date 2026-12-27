"""Canonical Pydantic v2 models and repository contract for Reference Models."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, Field

from rad_sdb.metadata.models import utc_now


class MappingStatus(StrEnum):
    CANDIDATE = "candidate"
    NEEDS_REVIEW = "needs_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    STALE = "stale"


class ReviewAction(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    REASSIGN = "reassign"


class ScopeRule(BaseModel, frozen=True):
    """Scoped positive or negative matching rule for a business concept."""

    table_patterns: tuple[str, ...] = ()
    negative_table_patterns: tuple[str, ...] = ()
    column_names: tuple[str, ...] = ()
    column_patterns: tuple[str, ...] = ()
    priority: int = 50


class ConceptDef(BaseModel, frozen=True):
    """Business concept in a versioned Reference Model."""

    id: str
    name: str
    description: str = ""
    aliases: tuple[str, ...] = ()
    allowed_types: tuple[str, ...] = ()
    scopes: tuple[ScopeRule, ...] = ()
    auto_approve_min_confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class ReferenceModelDoc(BaseModel, frozen=True):
    """YAML/JSON document format for a Reference Model version."""

    model_id: str
    version: str
    domain: str = "general"
    description: str = ""
    concepts: tuple[ConceptDef, ...] = ()


class ReferenceModelVersion(BaseModel, frozen=True):
    id: str
    workspace_id: str
    model_id: str
    version: str
    domain: str
    description: str = ""
    content_hash: str
    concepts: tuple[ConceptDef, ...] = ()
    created_at: datetime = Field(default_factory=utc_now)


class MappingEvidence(BaseModel, frozen=True):
    """Separate immutable evidence row explaining a semantic match score."""

    id: str
    candidate_id: str
    rule_name: str
    signal_type: str  # scope_exact | scope_negative | alias | type_match | name_similarity
    weight: float
    detail: str
    created_at: datetime = Field(default_factory=utc_now)


class MappingCandidate(BaseModel, frozen=True):
    id: str
    workspace_id: str
    source_id: str
    snapshot_id: str
    reference_model_version_id: str
    schema_name: str
    object_name: str
    column_name: str
    column_id: str
    column_hash: str
    concept_id: str
    concept_name: str
    confidence: float = Field(ge=0.0, le=1.0)
    status: MappingStatus = MappingStatus.CANDIDATE
    review_reason: str | None = None
    evidence: tuple[MappingEvidence, ...] = ()
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ReviewDecision(BaseModel, frozen=True):
    id: str
    workspace_id: str
    candidate_id: str
    reviewer: str
    action: ReviewAction
    new_concept_id: str | None = None
    rationale: str = ""
    created_at: datetime = Field(default_factory=utc_now)


class ReferenceModelRepository(Protocol):
    def save_version(self, model: ReferenceModelVersion) -> ReferenceModelVersion: ...
    def get_version(
        self, workspace_id: str, model_version_id: str
    ) -> ReferenceModelVersion | None: ...
    def list_versions(self, workspace_id: str) -> list[ReferenceModelVersion]: ...
    def save_candidates(self, candidates: list[MappingCandidate]) -> list[MappingCandidate]: ...
    def get_candidate(self, workspace_id: str, candidate_id: str) -> MappingCandidate | None: ...
    def list_candidates(
        self,
        workspace_id: str,
        *,
        source_id: str | None = None,
        snapshot_id: str | None = None,
        model_version_id: str | None = None,
        status: MappingStatus | None = None,
        limit: int = 200,
    ) -> list[MappingCandidate]: ...
    def update_candidate(self, candidate: MappingCandidate) -> MappingCandidate: ...
    def add_review_decision(self, decision: ReviewDecision) -> ReviewDecision: ...
    def list_review_decisions(
        self, workspace_id: str, candidate_id: str
    ) -> list[ReviewDecision]: ...
