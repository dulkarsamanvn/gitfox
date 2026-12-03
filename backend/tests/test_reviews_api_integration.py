"""Run reviews end to end over HTTP with PostgreSQL and mocked GitHub and model."""

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import Engine

from app.core.config import Settings
from app.db.database import Database
from app.integrations.github import GitHubClient, PullRequestFiles
from app.integrations.github_files import PullRequestFile
from app.main import create_app
from app.schemas.analysis import ReviewAnalysis
from app.services.llm_configuration import LlmConfigurationStore, LlmDraft, LlmError
from app.services.review_store import ReviewStore
from app.workflows import pr_preview, review

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL is not set"
    ),
]
ENDPOINT = "/api/v1/reviews"
PR_URL = "https://github.com/example/project/pull/42"
PATCH = "@@ -1 +1 @@\n-old\n+new"
FINDING = {
    "category": "bug",
    "file_path": "src/app.py",
    "title": "Wrong value",
    "explanation": "The new value is wrong.",
    "evidence": "+new",
    "suggestion": "Use the old value.",
    "confidence": "medium",
}


def _file(filename: str, patch: str | None = PATCH) -> PullRequestFile:
    changed = patch is not None
    return PullRequestFile(
        filename=filename,
        status="modified",
        additions=int(changed),
        deletions=int(changed),
        changes=2 * int(changed),
        patch=patch,
    )


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    client = AsyncMock(spec=GitHubClient)
    client.__aenter__.return_value = client
    client.get_pull_request_files.return_value = PullRequestFiles(
        metadata={
            "owner": "example",
            "repository": "project",
            "pr_number": 42,
            "pr_url": PR_URL,
            "title": "Change value",
            "author": "contributor",
            "state": "open",
            "merged": False,
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "changed_files": 2,
        },
        files=(_file("src/app.py"), _file("logo.png", None)),
    )
    monkeypatch.setattr(pr_preview, "GitHubClient", Mock(return_value=client))
    return client


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    generate = AsyncMock(
        return_value=ReviewAnalysis.model_validate(
            {
                "summary": "Two issues.",
                "findings": [
                    {**FINDING, "severity": "low", "line": None},
                    {**FINDING, "severity": "critical", "line": 1, "title": "Crash"},
                    {**FINDING, "severity": "high", "file_path": "src/invented.py", "line": 1},
                ],
            }
        )
    )
    monkeypatch.setattr(review, "generate_review", generate)
    return generate


def _app(engine: Engine, tmp_path: Path) -> FastAPI:
    settings = Settings(_env_file=None)
    path = tmp_path / "llm.json"
    LlmConfigurationStore(settings, path).save(
        LlmDraft(provider="openai", model="gpt-test", api_key="fake-key")
    )
    database = Database(None)
    database.engine = engine
    return create_app(settings, llm_settings_path=path, database=database)


@pytest.fixture
async def http(migrated_engine: Engine, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    app = _app(migrated_engine, tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client


async def _wait_for_final(http: httpx.AsyncClient, review_id: str) -> dict:
    for _ in range(200):
        body = (await http.get(f"{ENDPOINT}/{review_id}")).json()
        if body["status"] in {"completed", "failed"}:
            return body
        await asyncio.sleep(0.02)
    raise AssertionError("Review did not finish")


async def test_review_runs_end_to_end_and_is_readable(
    http: httpx.AsyncClient, github: AsyncMock, model: AsyncMock
) -> None:
    created = await http.post(ENDPOINT, json={"pr_url": PR_URL})
    assert created.status_code == 202
    review_id = created.json()["id"]

    body = await _wait_for_final(http, review_id)

    assert body["status"] == "completed"
    assert body["error_code"] is None
    assert (body["title"], body["summary"], body["model"]) == (
        "Change value",
        "Two issues.",
        "openai:gpt-test",
    )
    assert (body["files_seen"], body["files_reviewed"], body["files_skipped"]) == (2, 1, 1)
    assert [(f["path"], f["reviewed"], f["skip_reason"]) for f in body["files"]] == [
        ("src/app.py", True, None),
        ("logo.png", False, "binary_file"),
    ]
    # Sorted by severity; the invented file was rejected by validation.
    assert [(f["severity"], f["line"]) for f in body["findings"]] == [
        ("critical", 1),
        ("low", None),
    ]
    assert body["findings_count"] == 2
    assert "patch" not in body["files"][0]
    assert "fake-key" not in str(body)

    page = (await http.get(ENDPOINT)).json()
    assert page["total"] == 1
    assert page["items"][0]["id"] == review_id
    assert page["items"][0]["findings_count"] == 2
    assert "findings" not in page["items"][0]


async def test_failed_model_call_is_visible_as_failed_review(
    http: httpx.AsyncClient, github: AsyncMock, model: AsyncMock
) -> None:
    model.side_effect = LlmError("llm_rate_limited", "safe", 429)

    review_id = (await http.post(ENDPOINT, json={"pr_url": PR_URL})).json()["id"]
    body = await _wait_for_final(http, review_id)

    assert (body["status"], body["error_code"]) == ("failed", "llm_rate_limited")
    assert body["findings"] == []
    assert body["completed_at"] is not None


async def test_unknown_review_returns_404(http: httpx.AsyncClient) -> None:
    response = await http.get(f"{ENDPOINT}/{uuid4()}")
    assert (response.status_code, response.json()["detail"]["code"]) == (404, "review_not_found")


async def test_history_is_paginated_newest_first(
    http: httpx.AsyncClient, migrated_engine: Engine
) -> None:
    store = ReviewStore(migrated_engine)
    ids = [str(store.create(f"https://github.com/example/project/pull/{n}")) for n in (1, 2, 3)]

    first = (await http.get(f"{ENDPOINT}?limit=2")).json()
    second = (await http.get(f"{ENDPOINT}?limit=2&offset=2")).json()

    assert first["total"] == second["total"] == 3
    assert [item["id"] for item in first["items"] + second["items"]] == ids[::-1]
    assert (second["limit"], second["offset"]) == (2, 2)


async def test_startup_fails_reviews_interrupted_by_a_restart(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    store = ReviewStore(migrated_engine)
    pending = store.create(PR_URL)
    running = store.create(PR_URL)
    store.mark_running(running)

    app = _app(migrated_engine, tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            for review_id in (pending, running):
                body = (await http.get(f"{ENDPOINT}/{review_id}")).json()
                assert (body["status"], body["error_code"]) == ("failed", "review_interrupted")
