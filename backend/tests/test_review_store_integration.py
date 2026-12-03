"""Persist review lifecycles in a disposable, migrated PostgreSQL schema."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.integrations.github import PullRequestMetadata
from app.integrations.github_files import PullRequestFile
from app.models import Finding, Review, ReviewFile, ReviewStatus
from app.schemas.analysis import ReviewAnalysis
from app.services.diff_selection import select_diffs
from app.services.finding_validation import validate_findings
from app.services.review_store import ReviewStore, ReviewStoreError

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL is not set"
    ),
]
PR_URL = "https://github.com/example/project/pull/42"
PATCH = "@@ -1 +1 @@\n-old\n+new"
METADATA = PullRequestMetadata(
    owner="example",
    repository="project",
    pr_number=42,
    pr_url=PR_URL,
    title="Change value",
    author="contributor",
    state="open",
    merged=False,
    base_sha="a" * 40,
    head_sha="b" * 40,
    changed_files=2,
)
SELECTION = select_diffs(
    [
        PullRequestFile(
            filename="src/app.py",
            status="modified",
            additions=1,
            deletions=1,
            changes=2,
            patch=PATCH,
        ),
        PullRequestFile(
            filename="logo.png", status="added", additions=0, deletions=0, changes=0, patch=None
        ),
    ],
    settings=Settings(_env_file=None),
)
ANALYSIS = ReviewAnalysis.model_validate(
    {
        "summary": "One issue.",
        "findings": [
            {
                "severity": "medium",
                "category": "bug",
                "file_path": "src/app.py",
                "line": 1,
                "title": "Wrong value",
                "explanation": "The new value breaks callers.",
                "evidence": "+new",
                "suggestion": "Keep the old value.",
                "confidence": "medium",
            }
        ],
    }
)


@pytest.fixture
def store(migrated_engine: Engine) -> ReviewStore:
    return ReviewStore(migrated_engine)


def _review(engine: Engine, review_id) -> Review:
    with Session(engine) as session:
        return session.get_one(Review, review_id)


def test_create_records_a_pending_review_from_a_canonical_url(
    store: ReviewStore, migrated_engine: Engine
) -> None:
    review_id = store.create(PR_URL + "/")
    review = _review(migrated_engine, review_id)
    assert review.status == ReviewStatus.PENDING
    assert (review.pr_url, review.owner, review.repository, review.pr_number) == (
        PR_URL,
        "example",
        "project",
        42,
    )
    assert review.started_at is None


def test_completed_review_saves_report_coverage_and_findings(
    store: ReviewStore, migrated_engine: Engine
) -> None:
    review_id = store.create(PR_URL)
    store.mark_running(review_id)
    validated = validate_findings(ANALYSIS, SELECTION)
    store.complete(review_id, METADATA, SELECTION, validated, "anthropic:claude-test")

    review = _review(migrated_engine, review_id)
    assert review.status == ReviewStatus.COMPLETED
    assert (review.title, review.base_sha, review.head_sha) == ("Change value", "a" * 40, "b" * 40)
    assert review.summary == "One issue."
    assert (review.files_seen, review.files_reviewed, review.files_skipped) == (2, 1, 1)
    assert review.model == "anthropic:claude-test"
    assert review.error_code is None
    assert review.started_at is not None
    assert review.completed_at is not None
    with Session(migrated_engine) as session:
        files = session.scalars(select(ReviewFile).order_by(ReviewFile.path)).all()
        assert [(f.path, f.reviewed, f.skip_reason) for f in files] == [
            ("logo.png", False, "binary_file"),
            ("src/app.py", True, None),
        ]
        finding = session.scalars(select(Finding)).one()
        assert (finding.file_path, finding.line, finding.evidence) == ("src/app.py", 1, "+new")


def test_completed_review_without_model_marks_no_files_reviewed(
    store: ReviewStore, migrated_engine: Engine
) -> None:
    review_id = store.create(PR_URL)
    store.mark_running(review_id)
    store.complete(review_id, METADATA, SELECTION, None, None)

    review = _review(migrated_engine, review_id)
    assert review.status == ReviewStatus.COMPLETED
    assert (review.files_reviewed, review.summary, review.model) == (0, None, None)
    with Session(migrated_engine) as session:
        assert not any(session.scalars(select(ReviewFile.reviewed)).all())
        assert session.scalars(select(Finding)).all() == []


def test_failure_is_recorded_from_pending_or_running(
    store: ReviewStore, migrated_engine: Engine
) -> None:
    pending = store.create(PR_URL)
    store.fail(pending, "github_timeout")
    running = store.create(PR_URL)
    store.mark_running(running)
    store.fail(running, "llm_rate_limited")

    for review_id, code in ((pending, "github_timeout"), (running, "llm_rate_limited")):
        review = _review(migrated_engine, review_id)
        assert (review.status, review.error_code) == (ReviewStatus.FAILED, code)
        assert review.completed_at is not None


def test_invalid_transitions_are_rejected_without_changes(
    store: ReviewStore, migrated_engine: Engine
) -> None:
    review_id = store.create(PR_URL)
    with pytest.raises(ReviewStoreError) as error:
        store.complete(review_id, METADATA, SELECTION, None, None)  # Never started.
    assert error.value.code == "review_state_conflict"

    store.mark_running(review_id)
    store.fail(review_id, "llm_timeout")
    for action in (
        lambda: store.mark_running(review_id),
        lambda: store.fail(review_id, "internal_error"),
        lambda: store.complete(review_id, METADATA, SELECTION, None, None),
        lambda: store.mark_running(uuid4()),
    ):
        with pytest.raises(ReviewStoreError):
            action()

    review = _review(migrated_engine, review_id)
    assert (review.status, review.error_code) == (ReviewStatus.FAILED, "llm_timeout")
    with Session(migrated_engine) as session:
        assert session.scalars(select(ReviewFile)).all() == []


def test_failed_report_write_rolls_back_completely(
    store: ReviewStore, migrated_engine: Engine
) -> None:
    review_id = store.create(PR_URL)
    store.mark_running(review_id)
    duplicate = SELECTION.model_copy(update={"selected": SELECTION.selected * 2})

    with pytest.raises(IntegrityError):  # Unique path per review.
        store.complete(review_id, METADATA, duplicate, None, None)

    review = _review(migrated_engine, review_id)
    assert review.status == ReviewStatus.RUNNING
    with Session(migrated_engine) as session:
        assert session.scalars(select(ReviewFile)).all() == []
