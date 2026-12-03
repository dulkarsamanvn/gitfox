"""Keep only AI findings grounded in the selected patches."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from app.schemas.analysis import ReviewAnalysis, ReviewFinding
from app.services.diff_lines import PatchLines, map_patch
from app.services.diff_selection import DiffSelection

RejectionReason = Literal["unknown_file", "unsupported_evidence", "duplicate"]


class RejectedFinding(BaseModel):
    """Why a model finding was dropped; the model's text is not kept."""

    model_config = ConfigDict(strict=True, frozen=True)

    index: int = Field(ge=0, description="Position in the model's findings list.")
    file_path: str
    reason: RejectionReason


class ValidatedReview(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    summary: str = Field(repr=False)
    findings: tuple[ReviewFinding, ...] = Field(repr=False)
    rejected: tuple[RejectedFinding, ...]
    lines_cleared: int = Field(
        ge=0, description="Kept findings whose line was not an added line and was set to null."
    )

    @computed_field
    @property
    def findings_received(self) -> int:
        return len(self.findings) + len(self.rejected)


def _normalize(text: str) -> str:
    return " ".join(text.split())


def _evidence_supported(evidence: str, patch: PatchLines) -> bool:
    """Each evidence line must appear within one patch line, ignoring diff markers
    and whitespace differences. Evidence may quote part of a line."""
    patch_lines = [_normalize(line) for line in patch.text]
    evidence_lines = []
    for raw in evidence.splitlines():
        line = raw.strip()
        if line[:1] in {"+", "-"}:
            line = line[1:]
        line = _normalize(line)
        if line:
            evidence_lines.append(line)
    return bool(evidence_lines) and all(
        any(line in candidate for candidate in patch_lines) for line in evidence_lines
    )


def validate_findings(analysis: ReviewAnalysis, selection: DiffSelection) -> ValidatedReview:
    patches = {file.filename: map_patch(file.patch) for file in selection.selected}
    kept: list[ReviewFinding] = []
    rejected: list[RejectedFinding] = []
    seen: set[tuple[str, int | None, str]] = set()
    lines_cleared = 0

    for index, finding in enumerate(analysis.findings):
        patch = patches.get(finding.file_path)
        reason: RejectionReason | None = None
        cleared = False
        if patch is None:
            reason = "unknown_file"
        elif not _evidence_supported(finding.evidence, patch):
            reason = "unsupported_evidence"
        else:
            if finding.line is not None and finding.line not in patch.added:
                finding = finding.model_copy(update={"line": None})
                cleared = True
            key = (finding.file_path, finding.line, _normalize(finding.title).casefold())
            if key in seen:
                reason = "duplicate"
            else:
                seen.add(key)
        if reason is None:
            kept.append(finding)
            lines_cleared += cleared
        else:
            rejected.append(
                RejectedFinding(index=index, file_path=finding.file_path, reason=reason)
            )

    return ValidatedReview(
        summary=analysis.summary,
        findings=tuple(kept),
        rejected=tuple(rejected),
        lines_cleared=lines_cleared,
    )
