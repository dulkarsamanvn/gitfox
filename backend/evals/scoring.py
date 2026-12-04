"""Score validated findings against labelled issues.

A finding matches a labelled issue when it names the same file and, if it
gives a line, that line is within LINE_TOLERANCE of the labelled range. A
finding without a line matches when its title or explanation contains one of
the issue's keywords. Keywords never override a line that points elsewhere,
so a finding about other code that happens to share a word is not credited.
Each labelled issue can be
found once; later matches are duplicates. Findings that match nothing are
"unlabelled": they may be false positives or real issues the labels missed,
so read them before trusting precision. Precision counts both duplicates and
unlabelled findings as not useful.
"""

from dataclasses import asdict, dataclass, field

from app.schemas.analysis import ReviewFinding
from app.services.finding_validation import ValidatedReview
from evals.fixtures import ExpectedIssue

LINE_TOLERANCE = 2


@dataclass
class ScoredFinding:
    severity: str
    category: str
    file_path: str
    line: int | None
    title: str
    match: str | None
    """Labelled issue id, "duplicate:<id>", or None when unlabelled."""


@dataclass
class FixtureScore:
    fixture: str
    expected: int
    found: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)
    findings: list[ScoredFinding] = field(default_factory=list)
    rejected_by_validation: int = 0
    lines_cleared: int = 0
    error: str | None = None

    @property
    def matched(self) -> int:
        return sum(1 for f in self.findings if f.match and not f.match.startswith("duplicate:"))

    @property
    def duplicates(self) -> int:
        return sum(1 for f in self.findings if f.match and f.match.startswith("duplicate:"))

    @property
    def unlabelled(self) -> int:
        return sum(1 for f in self.findings if f.match is None)

    def as_dict(self) -> dict:
        return {
            **asdict(self),
            "matched": self.matched,
            "duplicates": self.duplicates,
            "unlabelled": self.unlabelled,
        }


def matches(finding: ReviewFinding, issue: ExpectedIssue) -> bool:
    if finding.file_path != issue.file_path:
        return False
    start, end = issue.lines
    if finding.line is not None:
        return start - LINE_TOLERANCE <= finding.line <= end + LINE_TOLERANCE
    text = f"{finding.title} {finding.explanation}".lower()
    return any(keyword in text for keyword in issue.keywords)


def score(name: str, expected: tuple[ExpectedIssue, ...], review: ValidatedReview) -> FixtureScore:
    result = FixtureScore(
        fixture=name,
        expected=len(expected),
        rejected_by_validation=len(review.rejected),
        lines_cleared=review.lines_cleared,
    )
    found: set[str] = set()
    for finding in review.findings:
        candidates = [issue for issue in expected if matches(finding, issue)]
        fresh = [issue for issue in candidates if issue.id not in found]
        if fresh:
            match = fresh[0].id
            found.add(match)
        elif candidates:
            match = f"duplicate:{candidates[0].id}"
        else:
            match = None
        result.findings.append(
            ScoredFinding(
                severity=finding.severity.value,
                category=finding.category.value,
                file_path=finding.file_path,
                line=finding.line,
                title=finding.title,
                match=match,
            )
        )
    result.found = [issue.id for issue in expected if issue.id in found]
    result.missed = [issue.id for issue in expected if issue.id not in found]
    return result


def totals(scores: list[FixtureScore]) -> dict:
    """Recall over labelled issues; precision counts unlabelled findings as wrong."""
    expected = sum(s.expected for s in scores)
    found = sum(len(s.found) for s in scores)
    matched = sum(s.matched for s in scores)
    reported = sum(len(s.findings) for s in scores)
    unlabelled = sum(s.unlabelled for s in scores)
    return {
        "fixtures": len(scores),
        "errors": sum(1 for s in scores if s.error),
        "expected": expected,
        "found": found,
        "recall": round(found / expected, 3) if expected else None,
        "findings": reported,
        "matched": matched,
        "duplicates": sum(s.duplicates for s in scores),
        "unlabelled": unlabelled,
        "precision": round(matched / reported, 3) if reported else None,
        "rejected_by_validation": sum(s.rejected_by_validation for s in scores),
        "lines_cleared": sum(s.lines_cleared for s in scores),
    }
