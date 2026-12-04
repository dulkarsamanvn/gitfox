"""Run the review graph with mocked GitHub, model, and storage boundaries."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.integrations.github import GitHubClient, GitHubClientError, PullRequestFiles
from app.integrations.github_files import PullRequestFile
from app.models import ReviewStatus
from app.schemas.analysis import ReviewAnalysis
from app.services.llm_configuration import LlmConfigurationStore, LlmDraft, LlmError
from app.services.review_store import ReviewStore, ReviewStoreError
from app.workflows import pr_preview, review

pytestmark = pytest.mark.anyio
PR_URL = "https://github.com/example/project/pull/42"
PATCH = "@@ -1 +1 @@\n-old\n+new"
REVIEW_ID = uuid4()
FINDING = {
    "severity": "high",
    "category": "bug",
    "line": 1,
    "title": "Wrong value",
    "explanation": "The new value is wrong.",
    "evidence": "+new",
    "suggestion": "Use the old value.",
    "confidence": "medium",
}
ANALYSIS = ReviewAnalysis.model_validate(
    {
        "summary": "Two findings.",
        "findings": [
            {**FINDING, "file_path": "src/app.py"},
            {**FINDING, "file_path": "src/invented.py"},
        ],
    }
)


def _file(filename: str) -> PullRequestFile:
    return PullRequestFile(
        filename=filename, status="modified", additions=1, deletions=1, changes=2, patch=PATCH
    )


def _fetched(files: tuple[PullRequestFile, ...]) -> PullRequestFiles:
    return PullRequestFiles(
        metadata={
            "owner": "example",
            "repository": "project",
            "pr_number": 42,
            "pr_url": PR_URL,
            "title": "PR 42",
            "author": "contributor",
            "state": "open",
            "merged": False,
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "changed_files": len(files),
        },
        files=files,
    )


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    client = AsyncMock(spec=GitHubClient)
    client.__aenter__.return_value = client
    client.get_pull_request_files.return_value = _fetched((_file("src/app.py"),))
    monkeypatch.setattr(pr_preview, "GitHubClient", Mock(return_value=client))
    return client


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    generate = AsyncMock(return_value=ANALYSIS)
    monkeypatch.setattr(review, "generate_review", generate)
    return generate


@pytest.fixture
def llm(tmp_path: Path) -> LlmConfigurationStore:
    store = LlmConfigurationStore(Settings(_env_file=None), tmp_path / "settings.json")
    store.save(LlmDraft(provider="anthropic", model="claude-test", api_key="fake-key"))
    return store


@pytest.fixture
def reviews() -> Mock:
    return Mock(spec=ReviewStore)


def _graph(llm: LlmConfigurationStore, reviews: Mock, **settings: object):
    return review.build_review_graph(Settings(_env_file=None, **settings), llm, reviews)


async def test_selected_changes_are_analyzed_validated_and_saved(
    github: AsyncMock, model: AsyncMock, llm: LlmConfigurationStore, reviews: Mock
) -> None:
    graph = _graph(llm, reviews, llm_max_output_tokens=8000, llm_timeout_seconds=60)

    updates = [
        update
        async for update in graph.astream(
            {"review_id": REVIEW_ID, "pr_url": PR_URL}, stream_mode="updates"
        )
    ]

    assert [list(update) for update in updates] == [
        ["fetch_pr"],
        ["select_diffs"],
        ["prepare_review_input"],
        ["analyze_changes"],
        ["validate_findings"],
        ["persist_report"],
    ]
    provider, name, key, review_input = model.await_args.args
    assert (provider, name, key.get_secret_value()) == ("anthropic", "claude-test", "fake-key")
    files = json.loads(review_input.user_content)["files"]
    assert [file["file_path"] for file in files] == ["src/app.py"]
    assert model.await_args.kwargs == {
        "max_tokens": 8000,
        "max_input_tokens": 16_000,
        "max_retries": 1,
        "max_retry_wait_seconds": 30,
        "timeout_seconds": 60,
    }

    review_id, metadata, selection, validated, model_name = reviews.complete.call_args.args
    assert review_id == REVIEW_ID
    assert metadata.pr_number == 42
    assert selection.files_selected == 1
    assert [f.file_path for f in validated.findings] == ["src/app.py"]
    assert [(r.index, r.reason) for r in validated.rejected] == [(1, "unknown_file")]
    assert model_name == "anthropic:claude-test"


async def test_final_output_has_validated_review_but_no_key_or_raw_analysis(
    github: AsyncMock, model: AsyncMock, llm: LlmConfigurationStore, reviews: Mock
) -> None:
    result = await _graph(llm, reviews).ainvoke({"review_id": REVIEW_ID, "pr_url": PR_URL})

    assert set(result) == {"review_id", "metadata", "selection", "model", "review"}
    assert result["review"].summary == ANALYSIS.summary
    assert "fake-key" not in repr(result)


async def test_nothing_selected_skips_the_model_but_saves_coverage(
    github: AsyncMock, model: AsyncMock, llm: LlmConfigurationStore, reviews: Mock
) -> None:
    github.get_pull_request_files.return_value = _fetched((_file("logo.png"),))

    result = await _graph(llm, reviews).ainvoke({"review_id": REVIEW_ID, "pr_url": PR_URL})

    assert set(result) == {"review_id", "metadata", "selection"}
    model.assert_not_awaited()
    _, _, selection, validated, model_name = reviews.complete.call_args.args
    assert selection.files_skipped == 1
    assert (validated, model_name) == (None, None)


async def test_missing_model_configuration_stops_before_calling_a_provider(
    github: AsyncMock, model: AsyncMock, tmp_path: Path, reviews: Mock
) -> None:
    llm = LlmConfigurationStore(Settings(_env_file=None), tmp_path / "settings.json")

    with pytest.raises(LlmError) as error:
        await _graph(llm, reviews).ainvoke({"review_id": REVIEW_ID, "pr_url": PR_URL})

    assert error.value.code == "llm_not_configured"
    model.assert_not_awaited()
    reviews.complete.assert_not_called()


async def test_preview_graph_never_calls_the_model(github: AsyncMock, model: AsyncMock) -> None:
    graph = pr_preview.build_pr_preview_graph(Settings(_env_file=None))

    result = await graph.ainvoke({"pr_url": PR_URL})

    assert "review" not in result
    model.assert_not_awaited()


async def test_run_review_marks_running_then_completes(
    github: AsyncMock, model: AsyncMock, llm: LlmConfigurationStore, reviews: Mock
) -> None:
    status = await review.run_review(_graph(llm, reviews), reviews, REVIEW_ID, PR_URL)

    assert status == ReviewStatus.COMPLETED
    reviews.mark_running.assert_called_once_with(REVIEW_ID)
    reviews.complete.assert_called_once()
    reviews.fail.assert_not_called()


@pytest.mark.parametrize(
    ("node", "error", "code"),
    [
        ("github", GitHubClientError("github_timeout", "safe"), "github_timeout"),
        ("model", LlmError("llm_rate_limited", "safe", 429), "llm_rate_limited"),
        ("model", RuntimeError("raw detail fake-key"), "internal_error"),
        ("store", ReviewStoreError("database_not_configured", "safe"), "database_not_configured"),
    ],
)
async def test_run_review_persists_failed_status_for_any_failed_node(
    github: AsyncMock,
    model: AsyncMock,
    llm: LlmConfigurationStore,
    reviews: Mock,
    node: str,
    error: Exception,
    code: str,
) -> None:
    {
        "github": github.get_pull_request_files,
        "model": model,
        "store": reviews.complete,
    }[node].side_effect = error

    status = await review.run_review(_graph(llm, reviews), reviews, REVIEW_ID, PR_URL)

    assert status == ReviewStatus.FAILED
    reviews.fail.assert_called_once_with(REVIEW_ID, code)


async def test_run_review_does_not_start_a_review_it_cannot_mark_running(
    github: AsyncMock, model: AsyncMock, llm: LlmConfigurationStore, reviews: Mock
) -> None:
    reviews.mark_running.side_effect = ReviewStoreError("review_state_conflict", "safe")

    with pytest.raises(ReviewStoreError):
        await review.run_review(_graph(llm, reviews), reviews, REVIEW_ID, PR_URL)

    github.get_pull_request_files.assert_not_awaited()
    reviews.fail.assert_not_called()


async def test_cancelled_review_is_recorded_and_cancellation_propagates(
    github: AsyncMock, llm: LlmConfigurationStore, reviews: Mock
) -> None:
    started = asyncio.Event()

    async def hang(_pr_url: str) -> PullRequestFiles:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    github.get_pull_request_files.side_effect = hang
    task = asyncio.create_task(review.run_review(_graph(llm, reviews), reviews, REVIEW_ID, PR_URL))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    reviews.fail.assert_called_once_with(REVIEW_ID, "review_cancelled")
