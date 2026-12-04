"""Check the labelled example PRs, the scoring rules, and the runner without a model."""

import json
from pathlib import Path

import pytest

from app.core.config import Settings
from app.schemas.analysis import ReviewAnalysis
from app.services.diff_lines import map_patch
from app.services.diff_selection import select_diffs
from app.services.finding_validation import validate_findings
from app.services.llm_configuration import LlmConfigurationStore, LlmDraft, LlmError
from evals import run
from evals.fixtures import ExpectedIssue, load_fixtures
from evals.scoring import score, totals

FIXTURES = load_fixtures()
BY_NAME = {fixture.name: fixture for fixture in FIXTURES}


def _finding(**values: object) -> dict:
    return {
        "severity": "high",
        "category": "security",
        "file_path": "app/users/search.py",
        "line": 5,
        "title": "SQL injection",
        "explanation": "User input reaches the query string.",
        "evidence": "WHERE name LIKE",
        "suggestion": "Use a parameterized query.",
        "confidence": "high",
        **values,
    }


def _validated(fixture_name: str, *findings: dict):
    fixture = BY_NAME[fixture_name]
    selection = select_diffs(fixture.files, settings=Settings(_env_file=None))
    analysis = ReviewAnalysis.model_validate({"summary": "s", "findings": list(findings)})
    return validate_findings(analysis, selection)


def test_there_are_three_fixtures_including_a_clean_one() -> None:
    assert sorted(BY_NAME) == ["go_clean_config", "py_user_search", "ts_profile_page"]
    assert BY_NAME["go_clean_config"].expected == ()
    assert sum(len(f.expected) for f in FIXTURES) == 4


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f.name)
def test_every_fixture_file_is_selected_and_labels_point_at_added_lines(fixture) -> None:
    selection = select_diffs(fixture.files, settings=Settings(_env_file=None))
    assert selection.skipped == ()
    patches = {file.filename: map_patch(file.patch) for file in selection.selected}
    ids = [issue.id for issue in fixture.expected]
    assert len(ids) == len(set(ids))
    for issue in fixture.expected:
        start, end = issue.lines
        assert start <= end
        assert set(range(start, end + 1)) & patches[issue.file_path].added, issue.id
        assert issue.keywords and all(word == word.lower() for word in issue.keywords)


def test_findings_match_by_line_or_keyword_in_the_same_file() -> None:
    review = _validated(
        "py_user_search",
        _finding(line=7),  # Within tolerance of lines 5-6.
        _finding(
            line=None,
            category="bug",
            title="Crash on empty input",
            explanation="len(ages) can be zero.",
            evidence="sum(ages) / len(ages)",
        ),
    )
    result = score("py_user_search", BY_NAME["py_user_search"].expected, review)
    assert result.found == ["sql-injection", "average-of-empty-list"]
    assert result.missed == []
    assert (result.matched, result.duplicates, result.unlabelled) == (2, 0, 0)


def test_far_lines_other_files_and_repeats_do_not_count_as_new_matches() -> None:
    review = _validated(
        "py_user_search",
        _finding(),
        _finding(line=6, title="Unsafe query"),  # Same issue again.
        _finding(
            line=10, title="Page math", explanation="Pages start at zero?", evidence="page * size"
        ),
        _finding(
            file_path="app/users/format.py",
            line=3,
            title="SQL injection",
            evidence="name.strip()",
        ),
    )
    result = score("py_user_search", BY_NAME["py_user_search"].expected, review)
    assert [f.match for f in result.findings] == [
        "sql-injection",
        "duplicate:sql-injection",
        None,
        None,
    ]
    assert result.missed == ["average-of-empty-list"]


def test_keyword_match_needs_the_labelled_file() -> None:
    issue = ExpectedIssue("x", "a.py", (1, 1), "bug", ("zero",), "")
    review = _validated(
        "py_user_search", _finding(title="Divide by zero", line=15, evidence="len(ages)")
    )
    assert score("f", (issue,), review).found == []


def test_totals_report_recall_and_precision() -> None:
    clean = score(
        "go_clean_config",
        (),
        _validated(
            "go_clean_config",
            _finding(
                file_path="internal/config/env.go",
                line=14,
                title="Ignored error",
                category="bug",
                evidence="strconv.Atoi(value)",
            ),
        ),
    )
    py = score(
        "py_user_search",
        BY_NAME["py_user_search"].expected,
        _validated(
            "py_user_search",
            _finding(),
            _finding(file_path="app/users/invented.py"),
        ),
    )
    summary = totals([clean, py])
    assert summary["expected"] == 2 and summary["found"] == 1 and summary["recall"] == 0.5
    assert summary["findings"] == 2 and summary["matched"] == 1 and summary["precision"] == 0.5
    assert summary["unlabelled"] == 1
    assert summary["rejected_by_validation"] == 1  # The invented file never reached scoring.


@pytest.fixture
def llm(tmp_path: Path) -> LlmConfigurationStore:
    store = LlmConfigurationStore(Settings(_env_file=None), tmp_path / "llm.json")
    store.save(LlmDraft(provider="openai", model="gpt-test", api_key="fake-key"))
    return store


def test_dry_run_never_calls_the_model(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    async def forbidden(*_args, **_kwargs):
        raise AssertionError("dry run must not call the model")

    monkeypatch.setattr(run, "generate_review", forbidden)
    assert run.main([], settings=Settings(_env_file=None)) == 0
    assert "Dry run only" in capsys.readouterr().out


def test_run_scores_each_fixture_and_saves_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, llm: LlmConfigurationStore
) -> None:
    calls = []

    async def fake_review(provider, model, key, review_input, **kwargs):
        calls.append((provider, model, kwargs["max_input_tokens"]))
        if "py-user-search" in review_input.user_content:
            return ReviewAnalysis.model_validate({"summary": "s", "findings": [_finding()]})
        if "ts-profile-page" in review_input.user_content:
            raise LlmError("llm_rate_limited", "safe", 429)
        return ReviewAnalysis.model_validate({"summary": "clean", "findings": []})

    monkeypatch.setattr(run, "generate_review", fake_review)
    output = tmp_path / "result.json"
    code = run.main(["--run", "--output", str(output)], settings=Settings(_env_file=None), llm=llm)

    assert code == 1  # One fixture failed.
    assert calls == [("openai", "gpt-test", 16_000)] * 3
    saved = json.loads(output.read_text())
    assert saved["model"] == "openai:gpt-test"
    assert saved["totals"]["found"] == 1 and saved["totals"]["errors"] == 1
    by_name = {f["fixture"]: f for f in saved["fixtures"]}
    assert by_name["py_user_search"]["missed"] == ["average-of-empty-list"]
    assert by_name["ts_profile_page"]["error"] == "llm_rate_limited"
    assert "fake-key" not in output.read_text()


def test_run_requires_a_configured_model(tmp_path: Path, capsys) -> None:
    unconfigured = LlmConfigurationStore(Settings(_env_file=None), tmp_path / "none.json")
    assert run.main(["--run"], settings=Settings(_env_file=None), llm=unconfigured) == 2
    assert "llm_not_configured" in capsys.readouterr().err


def test_unknown_fixture_names_are_rejected() -> None:
    with pytest.raises(SystemExit, match="Unknown fixture"):
        run.main(["--fixture", "missing"], settings=Settings(_env_file=None))
