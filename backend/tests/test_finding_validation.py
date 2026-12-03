"""Check diff line mapping and grounding of AI findings against selected patches."""

import pytest

from app.core.config import Settings
from app.integrations.github_files import PullRequestFile
from app.schemas.analysis import ReviewAnalysis
from app.services.diff_lines import map_patch
from app.services.diff_selection import DiffSelection, select_diffs
from app.services.finding_validation import validate_findings

PATCH = (
    "@@ -10,4 +10,5 @@ def total(items):\n"
    "     result = 0\n"
    "-    for i in range(len(items)):\n"
    "+    for i in range(len(items) - 1):\n"
    "+        log(i)\n"
    "         result += items[i]\n"
    "     return result\n"
    "@@ -40,2 +41,2 @@\n"
    "-OLD_LIMIT = 5\n"
    "+NEW_LIMIT = 50\n"
    " END = True\n"
)


def _selection(*files: tuple[str, str]) -> DiffSelection:
    """Select through the real selector so test patches must be valid."""
    inputs = []
    for filename, patch in files:
        lines = patch.split("\n")
        additions = sum(line.startswith("+") for line in lines)
        deletions = sum(line.startswith("-") for line in lines)
        inputs.append(
            PullRequestFile(
                filename=filename,
                status="modified",
                additions=additions,
                deletions=deletions,
                changes=additions + deletions,
                patch=patch,
            )
        )
    selection = select_diffs(inputs, settings=Settings(_env_file=None))
    assert selection.files_selected == len(files)
    return selection


def _analysis(*findings: dict) -> ReviewAnalysis:
    base = {
        "severity": "high",
        "category": "bug",
        "file_path": "src/total.py",
        "line": 11,
        "title": "Off-by-one",
        "explanation": "The loop skips the last item.",
        "evidence": "+    for i in range(len(items) - 1):",
        "suggestion": "Iterate over range(len(items)).",
        "confidence": "high",
    }
    return ReviewAnalysis.model_validate(
        {"summary": "Review summary.", "findings": [{**base, **finding} for finding in findings]}
    )


SELECTION = _selection(("src/total.py", PATCH))


def test_map_patch_tracks_new_side_added_lines() -> None:
    mapped = map_patch(PATCH)
    assert mapped.added == {11, 12, 41}
    assert "    for i in range(len(items)):" in mapped.text  # Deleted lines count as evidence.
    assert "@@ -40,2 +41,2 @@" not in mapped.text


def test_map_patch_handles_crlf_no_newline_marker_and_single_line_hunks() -> None:
    patch = "@@ -1 +1 @@\r\n-old\r\n+new\r\n\\ No newline at end of file\r\n"
    mapped = map_patch(patch)
    assert mapped.added == {1}
    assert mapped.text == ("old", "new")


def test_grounded_finding_is_kept_unchanged() -> None:
    analysis = _analysis({})
    review = validate_findings(analysis, SELECTION)
    assert review.findings == tuple(analysis.findings)
    assert review.rejected == ()
    assert review.lines_cleared == 0
    assert review.summary == "Review summary."
    assert review.findings_received == 1


def test_unknown_files_are_rejected() -> None:
    review = validate_findings(
        _analysis({"file_path": "src/invented.py"}, {"file_path": "SRC/total.py"}), SELECTION
    )
    assert review.findings == ()
    assert [(r.index, r.file_path, r.reason) for r in review.rejected] == [
        (0, "src/invented.py", "unknown_file"),
        (1, "SRC/total.py", "unknown_file"),
    ]


def test_skipped_files_are_not_reviewable() -> None:
    selection = DiffSelection(selected=(), skipped=())
    review = validate_findings(_analysis({}), selection)
    assert review.rejected[0].reason == "unknown_file"


@pytest.mark.parametrize(
    "evidence",
    [
        "for i in range(len(items) - 1):",  # Without diff marker.
        "for  i in range(len(items)  - 1):",  # Whitespace differences.
        "range(len(items) - 1)",  # Part of a line.
        "-    for i in range(len(items)):\n+    for i in range(len(items) - 1):",
        "     result = 0",  # Context line.
    ],
)
def test_evidence_matching_tolerates_markers_and_whitespace(evidence: str) -> None:
    review = validate_findings(_analysis({"evidence": evidence}), SELECTION)
    assert len(review.findings) == 1


@pytest.mark.parametrize(
    "evidence",
    [
        "for item in items:",
        "+    for i in range(len(items) - 1):\n+        delete_everything()",
        "NEW_LIMIT = 500",
        "+",
    ],
)
def test_evidence_not_in_the_patch_is_rejected(evidence: str) -> None:
    review = validate_findings(_analysis({"evidence": evidence}), SELECTION)
    assert review.findings == ()
    assert review.rejected[0].reason == "unsupported_evidence"


def test_evidence_must_come_from_the_finding_file() -> None:
    selection = _selection(("src/total.py", PATCH), ("src/other.py", "@@ -1 +1 @@\n-a\n+b\n"))
    review = validate_findings(_analysis({"file_path": "src/other.py"}), selection)
    assert review.rejected[0].reason == "unsupported_evidence"


@pytest.mark.parametrize("line", [10, 13, 14, 40, 999])
def test_lines_that_are_not_added_lines_are_cleared(line: int) -> None:
    review = validate_findings(_analysis({"line": line}), SELECTION)
    assert review.findings[0].line is None
    assert review.lines_cleared == 1


@pytest.mark.parametrize("line", [11, 12, 41, None])
def test_added_lines_and_null_lines_are_kept(line: int | None) -> None:
    review = validate_findings(_analysis({"line": line}), SELECTION)
    assert review.findings[0].line == line
    assert review.lines_cleared == 0


def test_duplicates_are_rejected_after_line_normalization() -> None:
    review = validate_findings(
        _analysis(
            {},
            {"title": "  off-by-one "},
            {"line": 999},
            {"line": 40},
            {"line": 12},
        ),
        SELECTION,
    )
    assert [finding.line for finding in review.findings] == [11, None, 12]
    assert [(r.index, r.reason) for r in review.rejected] == [(1, "duplicate"), (3, "duplicate")]
    assert review.lines_cleared == 1
    assert review.findings_received == 5


def test_rejections_do_not_keep_model_text() -> None:
    review = validate_findings(
        _analysis({"file_path": "src/invented.py", "title": "SECRET TITLE"}), SELECTION
    )
    assert "SECRET TITLE" not in review.model_dump_json()
