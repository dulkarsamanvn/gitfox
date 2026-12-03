"""Persist review lifecycle, coverage, and grounded findings."""

from uuid import UUID

from sqlalchemy import Engine, func, update
from sqlalchemy.orm import Session

from app.integrations.github import PullRequestMetadata
from app.integrations.github_url import parse_pull_request_url
from app.models import Finding, Review, ReviewFile, ReviewStatus
from app.services.diff_selection import DiffSelection
from app.services.finding_validation import ValidatedReview


class ReviewStoreError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _not_configured() -> ReviewStoreError:
    return ReviewStoreError("database_not_configured", "Review storage is not configured.")


class ReviewStore:
    """Synchronous repository; call from a thread pool in async code."""

    def __init__(self, engine: Engine | None) -> None:
        self._engine = engine

    def _session(self) -> Session:
        if self._engine is None:
            raise _not_configured()
        return Session(self._engine, expire_on_commit=False)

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
        with self._session() as session, session.begin():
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
        with self._session() as session, session.begin():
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
        with self._session() as session, session.begin():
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
        with self._session() as session, session.begin():
            self._transition(
                session,
                review_id,
                (ReviewStatus.PENDING, ReviewStatus.RUNNING),
                status=ReviewStatus.FAILED,
                error_code=error_code[:50],
                completed_at=func.now(),
            )
