"""Fetch and select PR patches, ask the active model for a review, ground and save it."""

import asyncio
from typing import Literal, NotRequired, TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from starlette.concurrency import run_in_threadpool

from app.core.config import Settings
from app.integrations.github import GitHubClientError, PullRequestMetadata
from app.integrations.llm_review import generate_review
from app.models import ReviewStatus
from app.schemas.analysis import ReviewAnalysis
from app.services.diff_selection import DiffSelection
from app.services.finding_validation import ValidatedReview, validate_findings
from app.services.llm_configuration import LlmConfigurationStore, LlmError
from app.services.review_store import ReviewStore, ReviewStoreError
from app.workflows.pr_preview import PreviewState, add_preview_nodes, route_after_selection


class ReviewRunInput(TypedDict):
    review_id: UUID
    pr_url: str


class ReviewState(PreviewState):
    review_id: UUID
    model: NotRequired[str]
    analysis: NotRequired[ReviewAnalysis]
    review: NotRequired[ValidatedReview]


class ReviewOutput(TypedDict):
    """Review is absent when no patch was selected, so the model was not called.
    Raw model output stays inside the graph; only grounded findings leave it."""

    review_id: UUID
    metadata: PullRequestMetadata
    selection: DiffSelection
    model: NotRequired[str]
    review: NotRequired[ValidatedReview]


def build_review_graph(
    settings: Settings, llm: LlmConfigurationStore, reviews: ReviewStore
) -> CompiledStateGraph:
    """Compile once per app; the provider key is resolved per run, never stored in state."""

    async def analyze_changes(state: ReviewState) -> dict[str, object]:
        provider, model, key = await run_in_threadpool(llm.active)
        analysis = await generate_review(
            provider,
            model,
            key,
            state["review_input"],
            max_tokens=settings.llm_max_output_tokens,
            max_input_tokens=settings.llm_max_input_tokens,
            max_retries=settings.llm_max_retries,
            max_retry_wait_seconds=settings.llm_retry_max_wait_seconds,
            timeout_seconds=settings.llm_timeout_seconds,
        )
        return {"analysis": analysis, "model": f"{provider}:{model}"[:100]}

    def validate_findings_node(state: ReviewState) -> dict[str, ValidatedReview]:
        return {"review": validate_findings(state["analysis"], state["selection"])}

    async def persist_report(state: ReviewState) -> dict[str, object]:
        await run_in_threadpool(
            reviews.complete,
            state["review_id"],
            state["metadata"],
            state["selection"],
            state.get("review"),
            state.get("model"),
        )
        return {}

    def route(state: ReviewState) -> Literal["prepare", "persist"]:
        return "prepare" if route_after_selection(state) == "prepare" else "persist"

    builder = StateGraph(ReviewState, input_schema=ReviewRunInput, output_schema=ReviewOutput)
    add_preview_nodes(builder, settings)
    builder.add_node("analyze_changes", analyze_changes)
    builder.add_node("validate_findings", validate_findings_node)
    builder.add_node("persist_report", persist_report)
    builder.add_edge(START, "fetch_pr")
    builder.add_edge("fetch_pr", "select_diffs")
    builder.add_conditional_edges(
        "select_diffs",
        route,
        {"prepare": "prepare_review_input", "persist": "persist_report"},
    )
    builder.add_edge("prepare_review_input", "analyze_changes")
    builder.add_edge("analyze_changes", "validate_findings")
    builder.add_edge("validate_findings", "persist_report")
    builder.add_edge("persist_report", END)
    return builder.compile()


def error_code(error: BaseException) -> str:
    """Only stable application codes are stored; anything else is internal_error."""
    if isinstance(error, (GitHubClientError, LlmError, ReviewStoreError)):
        return error.code
    return "internal_error"


async def run_review(
    graph: CompiledStateGraph, reviews: ReviewStore, review_id: UUID, pr_url: str
) -> ReviewStatus:
    """Run a pending review to a final stored status.

    A failure in any node is recorded as `failed` with a safe error code and is not
    re-raised, so a background task never leaves a review running. Cancellation is
    recorded too, then re-raised."""
    await run_in_threadpool(reviews.mark_running, review_id)
    try:
        await graph.ainvoke({"review_id": review_id, "pr_url": pr_url})
    except asyncio.CancelledError:
        await asyncio.shield(run_in_threadpool(reviews.fail, review_id, "review_cancelled"))
        raise
    except Exception as exc:
        await run_in_threadpool(reviews.fail, review_id, error_code(exc))
        return ReviewStatus.FAILED
    return ReviewStatus.COMPLETED
