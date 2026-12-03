"""Start reviews and read their reports and history."""

from collections.abc import Callable, Coroutine
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.api.json_routes import api_error
from app.api.pull_requests import PreviewErrorResponse, PullRequestPreviewRequest, _PreviewRoute
from app.schemas.reviews import (
    ReviewCreatedResponse,
    ReviewDetailResponse,
    ReviewPageResponse,
)
from app.services.llm_configuration import LlmConfigurationStore, LlmError
from app.services.review_runner import ReviewRunner
from app.services.review_store import ReviewStore, ReviewStoreError

_STORE_ERRORS = {
    "database_not_configured": (503, "Review storage is not configured."),
    "database_unavailable": (503, "Review storage is unavailable. Try again later."),
}


class ReviewCreateRequest(PullRequestPreviewRequest):
    """Same strict body as the preview: a single public PR URL."""


class _ReviewsRoute(_PreviewRoute):
    """Also return the safe error shape for invalid IDs and query parameters,
    without echoing the submitted values."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def safe_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                return api_error(
                    422, "invalid_request", "Check the review ID and query parameters."
                )

        return safe_handler


def _store_error(error: ReviewStoreError) -> JSONResponse:
    status, message = _STORE_ERRORS.get(error.code, (503, "Review storage failed."))
    return api_error(
        status, error.code if error.code in _STORE_ERRORS else "database_error", message
    )


def create_reviews_router(
    store: ReviewStore, llm: LlmConfigurationStore, runner: ReviewRunner
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/reviews", tags=["reviews"], route_class=_ReviewsRoute)
    errors = {status: {"model": PreviewErrorResponse} for status in (404, 422, 429, 503)}

    @router.post(
        "",
        status_code=202,
        response_model=ReviewCreatedResponse,
        summary="Start a review of a public pull request",
        responses={
            **errors,
            413: {"model": PreviewErrorResponse},
            415: {"model": PreviewErrorResponse},
        },
    )
    async def create_review(
        payload: ReviewCreateRequest,
    ) -> ReviewCreatedResponse | JSONResponse:
        """Create a pending review and run it in the background. Poll
        `GET /api/v1/reviews/{id}` for the result."""
        if not runner.try_reserve():
            return api_error(429, "review_busy", "Too many reviews are running. Try again shortly.")
        try:
            # Fail fast instead of fetching GitHub data for a review that cannot run.
            await run_in_threadpool(llm.active)
            review_id = await run_in_threadpool(store.create, payload.pr_url)
        except LlmError as exc:
            runner.release()
            return api_error(exc.status, exc.code, str(exc))
        except ReviewStoreError as exc:
            runner.release()
            return _store_error(exc)
        except BaseException:
            runner.release()
            raise
        runner.start(review_id, payload.pr_url)
        return ReviewCreatedResponse(id=review_id, status="pending", pr_url=payload.pr_url)

    @router.get("", response_model=ReviewPageResponse, responses=errors)
    async def list_reviews(
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> ReviewPageResponse | JSONResponse:
        """Review history, newest first."""
        try:
            return await run_in_threadpool(store.list_reviews, limit, offset)
        except ReviewStoreError as exc:
            return _store_error(exc)

    @router.get("/{review_id}", response_model=ReviewDetailResponse, responses=errors)
    async def get_review(review_id: UUID) -> ReviewDetailResponse | JSONResponse:
        """Status, coverage, and findings sorted by severity."""
        try:
            review = await run_in_threadpool(store.get, review_id)
        except ReviewStoreError as exc:
            return _store_error(exc)
        if review is None:
            return api_error(404, "review_not_found", "Review not found.")
        return review

    return router
