"""Run the review graph with mocked GitHub and model boundaries."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.config import Settings
from app.integrations.github import GitHubClient, PullRequestFiles
from app.integrations.github_files import PullRequestFile
from app.schemas.analysis import ReviewAnalysis
from app.services.llm_configuration import LlmConfigurationStore, LlmDraft, LlmError
from app.workflows import pr_preview, review

pytestmark = pytest.mark.anyio
PR_URL = "https://github.com/example/project/pull/42"
PATCH = "@@ -1 +1 @@\n-old\n+new"
ANALYSIS = ReviewAnalysis(summary="No issues in the selected change.", findings=[])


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
    monkeypatch.setattr(pr_preview, "GitHubClient", Mock(return_value=client))
    return client


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    generate = AsyncMock(return_value=ANALYSIS)
    monkeypatch.setattr(review, "generate_review", generate)
    return generate


@pytest.fixture
def store(tmp_path: Path) -> LlmConfigurationStore:
    store = LlmConfigurationStore(Settings(_env_file=None), tmp_path / "settings.json")
    store.save(LlmDraft(provider="anthropic", model="claude-test", api_key="fake-key"))
    return store


async def test_selected_changes_are_analyzed_with_the_active_model(
    github: AsyncMock, model: AsyncMock, store: LlmConfigurationStore
) -> None:
    github.get_pull_request_files.return_value = _fetched((_file("src/app.py"),))
    settings = Settings(_env_file=None, llm_max_output_tokens=8000, llm_timeout_seconds=60)
    graph = review.build_review_graph(settings, store)

    updates = [update async for update in graph.astream({"pr_url": PR_URL}, stream_mode="updates")]

    assert [list(update) for update in updates] == [
        ["fetch_pr"],
        ["select_diffs"],
        ["prepare_review_input"],
        ["analyze_changes"],
        ["validate_findings"],
    ]
    assert updates[-2]["analyze_changes"] == {"analysis": ANALYSIS}
    assert updates[-1]["validate_findings"]["review"].summary == ANALYSIS.summary
    provider, name, key, review_input = model.await_args.args
    assert (provider, name, key.get_secret_value()) == ("anthropic", "claude-test", "fake-key")
    files = json.loads(review_input.user_content)["files"]
    assert [file["file_path"] for file in files] == ["src/app.py"]
    assert model.await_args.kwargs == {"max_tokens": 8000, "timeout_seconds": 60}


async def test_final_output_has_validated_review_but_no_key_or_raw_analysis(
    github: AsyncMock, model: AsyncMock, store: LlmConfigurationStore
) -> None:
    github.get_pull_request_files.return_value = _fetched((_file("src/app.py"),))
    graph = review.build_review_graph(Settings(_env_file=None), store)

    result = await graph.ainvoke({"pr_url": PR_URL})

    assert set(result) == {"metadata", "selection", "review"}
    assert result["review"].summary == ANALYSIS.summary
    assert result["review"].findings == ()
    assert "fake-key" not in repr(result)


async def test_nothing_selected_skips_the_model(
    github: AsyncMock, model: AsyncMock, store: LlmConfigurationStore
) -> None:
    github.get_pull_request_files.return_value = _fetched((_file("logo.png"),))
    graph = review.build_review_graph(Settings(_env_file=None), store)

    result = await graph.ainvoke({"pr_url": PR_URL})

    assert set(result) == {"metadata", "selection"}
    model.assert_not_awaited()


async def test_missing_model_configuration_stops_before_calling_a_provider(
    github: AsyncMock, model: AsyncMock, tmp_path: Path
) -> None:
    github.get_pull_request_files.return_value = _fetched((_file("src/app.py"),))
    store = LlmConfigurationStore(Settings(_env_file=None), tmp_path / "settings.json")
    graph = review.build_review_graph(Settings(_env_file=None), store)

    with pytest.raises(LlmError) as error:
        await graph.ainvoke({"pr_url": PR_URL})

    assert error.value.code == "llm_not_configured"
    model.assert_not_awaited()


async def test_model_errors_propagate_unchanged(
    github: AsyncMock, model: AsyncMock, store: LlmConfigurationStore
) -> None:
    github.get_pull_request_files.return_value = _fetched((_file("src/app.py"),))
    failure = LlmError("llm_timeout", "The provider review request timed out.", 504)
    model.side_effect = failure
    graph = review.build_review_graph(Settings(_env_file=None), store)

    with pytest.raises(LlmError) as error:
        await graph.ainvoke({"pr_url": PR_URL})

    assert error.value is failure


async def test_preview_graph_never_calls_the_model(github: AsyncMock, model: AsyncMock) -> None:
    github.get_pull_request_files.return_value = _fetched((_file("src/app.py"),))
    graph = pr_preview.build_pr_preview_graph(Settings(_env_file=None))

    result = await graph.ainvoke({"pr_url": PR_URL})

    assert "review" not in result
    model.assert_not_awaited()


async def test_ungrounded_findings_are_removed_from_the_output(
    github: AsyncMock, model: AsyncMock, store: LlmConfigurationStore
) -> None:
    github.get_pull_request_files.return_value = _fetched((_file("src/app.py"),))
    finding = {
        "severity": "high",
        "category": "bug",
        "line": 1,
        "title": "Wrong value",
        "explanation": "The new value is wrong.",
        "evidence": "+new",
        "suggestion": "Use the old value.",
        "confidence": "medium",
    }
    model.return_value = ReviewAnalysis.model_validate(
        {
            "summary": "Two findings.",
            "findings": [
                {**finding, "file_path": "src/app.py"},
                {**finding, "file_path": "src/invented.py"},
            ],
        }
    )
    graph = review.build_review_graph(Settings(_env_file=None), store)

    result = await graph.ainvoke({"pr_url": PR_URL})

    assert [f.file_path for f in result["review"].findings] == ["src/app.py"]
    assert [(r.index, r.reason) for r in result["review"].rejected] == [(1, "unknown_file")]
