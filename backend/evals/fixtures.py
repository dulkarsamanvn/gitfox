"""Load labelled example PRs into the same types the review workflow uses."""

import json
from dataclasses import dataclass
from pathlib import Path

from app.integrations.github import PullRequestMetadata
from app.integrations.github_files import PullRequestFile

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@dataclass(frozen=True)
class ExpectedIssue:
    id: str
    file_path: str
    lines: tuple[int, int]
    """Inclusive new-side line range where the issue is."""
    category: str
    keywords: tuple[str, ...]
    """Lowercase words; one in a finding's title or explanation also counts as a match."""
    note: str


@dataclass(frozen=True)
class Fixture:
    name: str
    description: str
    metadata: PullRequestMetadata
    files: tuple[PullRequestFile, ...]
    expected: tuple[ExpectedIssue, ...]


def _patch(file: dict) -> str:
    if "content" in file:
        lines = file["content"]
        return "\n".join([f"@@ -0,0 +1,{len(lines)} @@", *(f"+{line}" for line in lines)])
    return "\n".join(file["patch_lines"])


def _file(raw: dict) -> PullRequestFile:
    patch = _patch(raw)
    body = patch.split("\n")
    additions = sum(line.startswith("+") for line in body)
    deletions = sum(line.startswith("-") for line in body)
    return PullRequestFile(
        filename=raw["filename"],
        previous_filename=raw.get("previous_filename"),
        status=raw["status"],
        additions=additions,
        deletions=deletions,
        changes=additions + deletions,
        patch=patch,
    )


def load_fixture(path: Path, number: int = 1) -> Fixture:
    raw = json.loads(path.read_text(encoding="utf-8"))
    files = tuple(_file(file) for file in raw["files"])
    repository = raw["name"].replace("_", "-")
    metadata = PullRequestMetadata(
        owner="gitfox-eval",
        repository=repository,
        pr_number=number,
        pr_url=f"https://github.com/gitfox-eval/{repository}/pull/{number}",
        title=raw["title"],
        author="gitfox-eval",
        state="open",
        merged=False,
        base_sha="0" * 40,
        head_sha="1" * 40,
        changed_files=len(files),
    )
    expected = tuple(
        ExpectedIssue(
            id=issue["id"],
            file_path=issue["file_path"],
            lines=(issue["lines"][0], issue["lines"][1]),
            category=issue["category"],
            keywords=tuple(word.lower() for word in issue["keywords"]),
            note=issue["note"],
        )
        for issue in raw["expected"]
    )
    return Fixture(raw["name"], raw["description"], metadata, files, expected)


def load_fixtures(names: list[str] | None = None) -> list[Fixture]:
    paths = sorted(FIXTURES_DIR.glob("*.json"))
    fixtures = [load_fixture(path, number) for number, path in enumerate(paths, start=1)]
    if names:
        unknown = set(names) - {fixture.name for fixture in fixtures}
        if unknown:
            raise SystemExit(f"Unknown fixture(s): {', '.join(sorted(unknown))}")
        fixtures = [fixture for fixture in fixtures if fixture.name in names]
    return fixtures
