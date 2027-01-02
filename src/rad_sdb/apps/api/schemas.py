"""Pydantic request/response schemas for ``/api/v1``."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from rad_sdb.metadata.models import ProviderType
from rad_sdb.reference_model.models import ReviewAction


class CreateSourceRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    provider: ProviderType
    database_name: str = Field(default="", max_length=512)
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = None
    password: str | None = Field(default=None, repr=False)
    connection_url: str | None = Field(default=None, repr=False)
    secret_ref_uri: str = Field(default="none://")
    include_schemas: list[str] = Field(default_factory=list)
    exclude_schemas: list[str] = Field(default_factory=list)
    extra_options: dict[str, Any] = Field(default_factory=dict)
    schedule_interval_minutes: int | None = Field(default=None, ge=1)


class TestSourceConfigRequest(BaseModel):
    provider: ProviderType
    database_name: str = Field(default="", max_length=512)
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = None
    password: str | None = Field(default=None, repr=False)
    connection_url: str | None = Field(default=None, repr=False)
    secret_ref_uri: str = Field(default="none://")
    extra_options: dict[str, Any] = Field(default_factory=dict)


class TriggerScanRequest(BaseModel):
    trigger: str = Field(default="manual")
    allow_empty_snapshot: bool = Field(default=False)
    enqueue_only: bool = Field(default=False)


class ImportReferenceModelRequest(BaseModel):
    content: str = Field(min_length=1)
    format: str = Field(default="yaml", pattern="^(yaml|json)$")
    source_id: str | None = None


class RunMatchRequest(BaseModel):
    model_version_id: str
    snapshot_id: str | None = None
    min_confidence: float = Field(default=0.20, ge=0.0, le=1.0)
    include_views: bool = False


class SubmitReviewRequest(BaseModel):
    action: ReviewAction
    reviewer: str = Field(default="reviewer")
    rationale: str = Field(default="")
    new_concept_id: str | None = None


class PaginatedResponse(BaseModel):
    items: list[Any]
    total: int
    limit: int
    offset: int
    next_offset: int | None = None
