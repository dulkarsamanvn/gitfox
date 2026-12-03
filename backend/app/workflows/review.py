"""Fetch and select PR patches, ask the active model for a review, and ground it."""

from typing import NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from starlette.concurrency import run_in_threadpool

from app.core.config import Settings
from app.integrations.github import PullRequestMetadata
from app.integrations.llm_review import generate_review
from app.schemas.analysis import ReviewAnalysis
from app.services.diff_selection import DiffSelection
from app.services.finding_validation import ValidatedReview, validate_findings
from app.services.llm_configuration import LlmConfigurationStore
from app.workflows.pr_preview import (
    PreviewInput,
    PreviewState,
    add_preview_nodes,
    route_after_selection,
)


class ReviewState(PreviewState):
    analysis: NotRequired[ReviewAnalysis]
    review: NotRequired[ValidatedReview]


class ReviewOutput(TypedDict):
    """Review is absent when no patch was selected, so the model was not called.
    Raw model output stays inside the graph; only grounded findings leave it."""

    metadata: PullRequestMetadata
    selection: DiffSelection
    review: NotRequired[ValidatedReview]


def build_review_graph(settings: Settings, store: LlmConfigurationStore) -> CompiledStateGraph:
    """Compile once per app; the provider key is resolved per run, never stored in state."""

    async def analyze_changes(state: ReviewState) -> dict[str, ReviewAnalysis]:
        provider, model, key = await run_in_threadpool(store.active)
        analysis = await generate_review(
            provider,
            model,
            key,
            state["review_input"],
            max_tokens=settings.llm_max_output_tokens,
            timeout_seconds=settings.llm_timeout_seconds,
        )
        return {"analysis": analysis}

    def validate_findings_node(state: ReviewState) -> dict[str, ValidatedReview]:
        return {"review": validate_findings(state["analysis"], state["selection"])}

    builder = StateGraph(ReviewState, input_schema=PreviewInput, output_schema=ReviewOutput)
    add_preview_nodes(builder, settings)
    builder.add_node("analyze_changes", analyze_changes)
    builder.add_node("validate_findings", validate_findings_node)
    builder.add_edge(START, "fetch_pr")
    builder.add_edge("fetch_pr", "select_diffs")
    builder.add_conditional_edges(
        "select_diffs",
        route_after_selection,
        {"prepare": "prepare_review_input", "finish": END},
    )
    builder.add_edge("prepare_review_input", "analyze_changes")
    builder.add_edge("analyze_changes", "validate_findings")
    builder.add_edge("validate_findings", END)
    return builder.compile()
