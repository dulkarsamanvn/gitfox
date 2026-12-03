"""Public review responses; no patches, keys, or raw model output."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.models import FindingCategory, FindingConfidence, FindingSeverity, ReviewStatus


class _Response(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ReviewFileResponse(_Response):
    path: str
    status: str
    additions: int
    deletions: int
    reviewed: bool
    skip_reason: str | None


class FindingResponse(_Response):
    id: UUID
    severity: FindingSeverity
    category: FindingCategory
    file_path: str
    line: int | None
    title: str
    explanation: str
    evidence: str
    suggestion: str
    confidence: FindingConfidence


class ReviewSummaryResponse(_Response):
    id: UUID
    pr_url: str
    owner: str
    repository: str
    pr_number: int
    title: str | None
    status: ReviewStatus
    files_seen: int
    files_reviewed: int
    files_skipped: int
    findings_count: int
    model: str | None
    error_code: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


class ReviewDetailResponse(ReviewSummaryResponse):
    summary: str | None
    base_sha: str | None
    head_sha: str | None
    files: list[ReviewFileResponse]
    findings: list[FindingResponse]


class ReviewPageResponse(BaseModel):
    items: list[ReviewSummaryResponse]
    total: int
    limit: int
    offset: int


class ReviewCreatedResponse(BaseModel):
    id: UUID
    status: ReviewStatus
    pr_url: str
