"""Run reviews as tracked background tasks with a concurrency cap."""

import asyncio
import logging
from uuid import UUID

from langgraph.graph.state import CompiledStateGraph

from app.services.review_store import ReviewStore
from app.workflows.review import run_review

logger = logging.getLogger(__name__)


class ReviewRunner:
    """Single-process runner. Slots are reserved before a review row is created so
    concurrent requests cannot exceed the cap."""

    def __init__(self, graph: CompiledStateGraph, store: ReviewStore, max_concurrent: int) -> None:
        self._graph = graph
        self._store = store
        self._max = max_concurrent
        self._reserved = 0
        self._tasks: set[asyncio.Task[object]] = set()

    def try_reserve(self) -> bool:
        if self._reserved >= self._max:
            return False
        self._reserved += 1
        return True

    def release(self) -> None:
        self._reserved = max(0, self._reserved - 1)

    def start(self, review_id: UUID, pr_url: str) -> None:
        """Start a review using a slot already reserved by try_reserve."""
        task = asyncio.create_task(
            run_review(self._graph, self._store, review_id, pr_url),
            name=f"review-{review_id}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[object]) -> None:
        self._tasks.discard(task)
        self.release()
        if not task.cancelled() and task.exception() is not None:
            # run_review records node failures itself; this covers storage failures
            # while marking a review running or failed. Log the type only.
            logger.error("Review task %s ended with %s", task.get_name(), type(task.exception()))

    async def shutdown(self) -> None:
        """Cancel running reviews; each records itself as failed before stopping."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
