"""Persist review lifecycle, coverage, and grounded findings."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import Engine, func, select, update
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session, selectinload

from app.integrations.github import PullRequestMetadata
from app.integrations.github_url import parse_pull_request_url
from app.models import Finding, FindingSeverity, Review, ReviewFile, ReviewStatus
from app.schemas.reviews import (
    ReviewDetailResponse,
    ReviewPageResponse,
    ReviewSummaryResponse,
)
from app.services.diff_selection import DiffSelection
from app.services.finding_validation import ValidatedReview

_SEVERITY_ORDER = {severity: rank for rank, severity in enumerate(FindingSeverity)}


class ReviewStoreError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class ReviewStore:
    """Synchronous repository; call from a thread pool in async code."""

    def __init__(self, engine: Engine | None) -> None:
        self._engine = engine

    @contextmanager
    def _transaction(self) -> Iterator[Session]:
        """Connection problems become a stable error; constraint errors still raise."""
        if self._engine is None:
            raise ReviewStoreError("database_not_configured", "Review storage is not configured.")
        try:
            with Session(self._engine, expire_on_commit=False) as session, session.begin():
                yield session
        except (OperationalError, InterfaceError):
            raise ReviewStoreError(
                "database_unavailable", "Review storage is unavailable."
            ) from None

    def _transition(
        self,
        session: Session,
        review_id: UUID,
        allowed: tuple[ReviewStatus, ...],
        **values: object,
    ) -> None:
        result = session.execute(
            update(Review)
            .where(Review.id == review_id, Review.status.in_(allowed))
            .values(**values)
        )
        if result.rowcount != 1:
            raise ReviewStoreError(
                "review_state_conflict", "The review is missing or not in the expected state."
            )

    def create(self, pr_url: str) -> UUID:
        """Record a pending review for a validated public PR URL."""
        parsed = parse_pull_request_url(pr_url)
        with self._transaction() as session:
            review = Review(
                pr_url=parsed.pr_url,
                owner=parsed.owner,
                repository=parsed.repository,
                pr_number=parsed.pr_number,
                status=ReviewStatus.PENDING,
            )
            session.add(review)
            session.flush()
            return review.id

    def mark_running(self, review_id: UUID) -> None:
        with self._transaction() as session:
            self._transition(
                session,
                review_id,
                (ReviewStatus.PENDING,),
                status=ReviewStatus.RUNNING,
                started_at=func.now(),
            )

    def complete(
        self,
        review_id: UUID,
        metadata: PullRequestMetadata,
        selection: DiffSelection,
        review: ValidatedReview | None,
        model: str | None,
    ) -> None:
        """Save the report in one transaction. Selected files count as reviewed only
        when the model ran; skipped files keep their reasons. No patches are stored."""
        reviewed = review is not None
        with self._transaction() as session:
            self._transition(
                session,
                review_id,
                (ReviewStatus.RUNNING,),
                status=ReviewStatus.COMPLETED,
                title=metadata.title,
                base_sha=metadata.base_sha,
                head_sha=metadata.head_sha,
                summary=review.summary if review else None,
                files_seen=selection.files_seen,
                files_reviewed=selection.files_selected if reviewed else 0,
                files_skipped=selection.files_skipped,
                model=model,
                error_code=None,
                completed_at=func.now(),
            )
            session.add_all(
                ReviewFile(
                    review_id=review_id,
                    path=file.filename,
                    status=file.status,
                    additions=file.additions,
                    deletions=file.deletions,
                    reviewed=reviewed,
                    skip_reason=None,
                )
                for file in selection.selected
            )
            session.add_all(
                ReviewFile(
                    review_id=review_id,
                    path=file.filename,
                    status=file.status,
                    additions=file.additions,
                    deletions=file.deletions,
                    reviewed=False,
                    skip_reason=file.reason,
                )
                for file in selection.skipped
            )
            if review is not None:
                session.add_all(
                    Finding(review_id=review_id, **finding.model_dump())
                    for finding in review.findings
                )

    def fail(self, review_id: UUID, error_code: str) -> None:
        with self._transaction() as session:
            self._transition(
                session,
                review_id,
                (ReviewStatus.PENDING, ReviewStatus.RUNNING),
                status=ReviewStatus.FAILED,
                error_code=error_code[:50],
                completed_at=func.now(),
            )

    def fail_interrupted(self) -> int:
        """Mark reviews left unfinished by a previous process as failed.

        Assumes a single API process owns all running reviews."""
        with self._transaction() as session:
            result = session.execute(
                update(Review)
                .where(Review.status.in_((ReviewStatus.PENDING, ReviewStatus.RUNNING)))
                .values(
                    status=ReviewStatus.FAILED,
                    error_code="review_interrupted",
                    completed_at=func.now(),
                )
            )
            return result.rowcount

    def get(self, review_id: UUID) -> ReviewDetailResponse | None:
        with self._transaction() as session:
            review = session.scalar(
                select(Review)
                .where(Review.id == review_id)
                .options(selectinload(Review.files), selectinload(Review.findings))
            )
            if review is None:
                return None
            files = sorted(review.files, key=lambda f: (f.reviewed is False, f.path))
            findings = sorted(
                review.findings,
                key=lambda f: (
                    _SEVERITY_ORDER[f.severity],
                    f.file_path,
                    f.line is None,
                    f.line or 0,
                ),
            )
            return ReviewDetailResponse.model_validate(
                {
                    **ReviewSummaryResponse.model_validate(
                        {**_columns(review), "findings_count": len(findings)}
                    ).model_dump(),
                    "summary": review.summary,
                    "base_sha": review.base_sha,
                    "head_sha": review.head_sha,
                    "files": files,
                    "findings": findings,
                }
            )

    def list_reviews(self, limit: int, offset: int) -> ReviewPageResponse:
        """Newest first; findings are counted, not loaded."""
        counts = (
            select(Finding.review_id, func.count().label("findings_count"))
            .group_by(Finding.review_id)
            .subquery()
        )
        with self._transaction() as session:
            total = session.scalar(select(func.count()).select_from(Review)) or 0
            rows = session.execute(
                select(Review, func.coalesce(counts.c.findings_count, 0))
                .outerjoin(counts, counts.c.review_id == Review.id)
                .order_by(Review.created_at.desc(), Review.id.desc())
                .limit(limit)
                .offset(offset)
            ).all()
            items = [
                ReviewSummaryResponse.model_validate(
                    {**_columns(review), "findings_count": findings_count}
                )
                for review, findings_count in rows
            ]
        return ReviewPageResponse(items=items, total=total, limit=limit, offset=offset)


def _columns(review: Review) -> dict[str, object]:
    return {column.key: getattr(review, column.key) for column in Review.__table__.columns}
