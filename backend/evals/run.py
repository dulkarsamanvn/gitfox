"""Measure review quality on the labelled example PRs.

    python -m evals.run            # dry run: check fixtures, estimate tokens, no model calls
    python -m evals.run --run      # review each fixture with the active model and score it
    python -m evals.run --run --fixture py_user_search

The model and key come from the LLM settings saved in the app (or backend/.env).
--run spends model credits: one review per fixture, plus retries. GitHub is not
used. Results are written to evals/results/ (git-ignored).
"""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import Settings, get_settings
from app.integrations.llm_review import estimate_input_tokens, generate_review
from app.services.diff_selection import select_diffs
from app.services.finding_validation import validate_findings
from app.services.llm_configuration import LlmConfigurationStore, LlmError
from app.services.review_input import build_review_input
from evals.fixtures import Fixture, load_fixtures
from evals.scoring import FixtureScore, score, totals

RESULTS_DIR = Path(__file__).parent / "results"


def _prepare(fixture: Fixture, settings: Settings):
    selection = select_diffs(fixture.files, settings=settings)
    if selection.skipped:
        reasons = ", ".join(f"{f.filename} ({f.reason})" for f in selection.skipped)
        raise ValueError(f"{fixture.name}: files were skipped: {reasons}")
    return selection, build_review_input(fixture.metadata, selection)


async def _review(fixture: Fixture, settings: Settings, llm: LlmConfigurationStore) -> FixtureScore:
    selection, review_input = _prepare(fixture, settings)
    provider, model, key = llm.active()
    try:
        analysis = await generate_review(
            provider,
            model,
            key,
            review_input,
            max_tokens=settings.llm_max_output_tokens,
            max_input_tokens=settings.llm_max_input_tokens,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            max_retry_wait_seconds=settings.llm_retry_max_wait_seconds,
        )
    except LlmError as exc:
        return FixtureScore(fixture=fixture.name, expected=len(fixture.expected), error=exc.code)
    return score(fixture.name, fixture.expected, validate_findings(analysis, selection))


def _print_table(scores: list[FixtureScore]) -> None:
    print(f"\n{'fixture':<20} {'found':>7} {'findings':>9} {'matched':>8} {'unlabelled':>11}")
    for s in scores:
        if s.error:
            print(f"{s.fixture:<20} error: {s.error}")
            continue
        print(
            f"{s.fixture:<20} {len(s.found)}/{s.expected:<5} {len(s.findings):>9} "
            f"{s.matched:>8} {s.unlabelled:>11}"
        )
        for f in s.findings:
            location = f"{f.file_path}:{f.line}" if f.line else f.file_path
            print(f"    [{f.match or 'UNLABELLED'}] {f.severity} {location} - {f.title}")
        for issue in s.missed:
            print(f"    [MISSED] {issue}")


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    llm: LlmConfigurationStore | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--run", action="store_true", help="call the model (spends credits)")
    parser.add_argument("--fixture", action="append", help="limit to a fixture name (repeatable)")
    parser.add_argument(
        "--output", type=Path, help="results file (default: evals/results/<time>.json)"
    )
    args = parser.parse_args(argv)

    settings = settings or get_settings()
    fixtures = load_fixtures(args.fixture)

    print(f"{len(fixtures)} fixture(s); token budget {settings.llm_max_input_tokens}")
    for fixture in fixtures:
        _, review_input = _prepare(fixture, settings)
        tokens = estimate_input_tokens(review_input)
        print(
            f"  {fixture.name:<20} {len(fixture.files)} files, {len(fixture.expected)} labelled, "
            f"~{tokens} input tokens"
        )
    if not args.run:
        print("\nDry run only. Add --run to review the fixtures with the active model.")
        return 0

    llm = llm or LlmConfigurationStore(settings)
    try:
        provider, model, _ = llm.active()
    except LlmError as exc:
        print(f"Cannot run: {exc} ({exc.code})", file=sys.stderr)
        return 2
    print(f"\nReviewing with {provider}:{model} ...")

    async def run_all() -> list[FixtureScore]:
        return [await _review(fixture, settings, llm) for fixture in fixtures]

    scores = asyncio.run(run_all())
    _print_table(scores)
    summary = totals(scores)
    print("\nTotals:", json.dumps(summary))

    output = args.output or RESULTS_DIR / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {
                "model": f"{provider}:{model}",
                "created_at": datetime.now(UTC).isoformat(),
                "totals": summary,
                "fixtures": [s.as_dict() for s in scores],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Saved {output}")
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
