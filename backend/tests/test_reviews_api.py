"""Review endpoints without a database: validation, fail-fast checks, and the cap."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app
from app.services import review_runner
from app.services.llm_configuration import LlmConfigurationStore, LlmDraft
from app.services.review_store import ReviewStore

pytestmark = pytest.mark.anyio
ENDPOINT = "/api/v1/reviews"
PR_URL = "https://github.com/example/project/pull/42"


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)


def _configured_llm(path: Path, settings: Settings) -> Path:
    LlmConfigurationStore(settings, path).save(
        LlmDraft(provider="openai", model="gpt-test", api_key="fake-key")
    )
    return path


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    settings = _settings()
    app = create_app(settings, llm_settings_path=_configured_llm(tmp_path / "llm.json", settings))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            yield http


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"pr_url": "https://gitlab.com/example/project/pull/42"}, "invalid_pr_url"),
        ({"pr_url": PR_URL + "?x=1"}, "invalid_pr_url"),
        ({"pr_url": PR_URL, "extra": True}, "invalid_request"),
        ({}, "invalid_pr_url"),  # Missing URL, as in the preview endpoint.
        ([], "invalid_request"),
    ],
)
async def test_invalid_bodies_are_rejected(
    client: httpx.AsyncClient, body: object, code: str
) -> None:
    response = await client.post(ENDPOINT, json=body)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == code
    assert "gitlab" not in response.text


async def test_content_type_and_size_limits(client: httpx.AsyncClient) -> None:
    response = await client.post(ENDPOINT, content=b"pr_url=x")
    assert (response.status_code, response.json()["detail"]["code"]) == (
        415,
        "unsupported_media_type",
    )
    response = await client.post(ENDPOINT, json={"pr_url": "x" * 5000})
    assert response.status_code == 413


async def test_unconfigured_model_fails_fast_and_frees_the_slot(tmp_path: Path) -> None:
    app = create_app(_settings(max_concurrent_reviews=1), llm_settings_path=tmp_path / "llm.json")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            for _ in range(3):
                response = await http.post(ENDPOINT, json={"pr_url": PR_URL})
                assert response.status_code == 422
                assert response.json()["detail"]["code"] == "llm_not_configured"


async def test_missing_database_returns_503_and_frees_the_slot(tmp_path: Path) -> None:
    settings = _settings(max_concurrent_reviews=1)
    app = create_app(settings, llm_settings_path=_configured_llm(tmp_path / "llm.json", settings))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            for _ in range(3):
                response = await http.post(ENDPOINT, json={"pr_url": PR_URL})
                assert response.status_code == 503
                assert response.json()["detail"]["code"] == "database_not_configured"
            for path in (ENDPOINT, f"{ENDPOINT}/{uuid4()}"):
                response = await http.get(path)
                assert response.status_code == 503
                assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "path",
    [
        f"{ENDPOINT}/not-a-uuid",
        f"{ENDPOINT}?limit=0",
        f"{ENDPOINT}?limit=101",
        f"{ENDPOINT}?offset=-1",
        f"{ENDPOINT}?limit=abc",
    ],
)
async def test_invalid_ids_and_queries_are_not_echoed(client: httpx.AsyncClient, path: str) -> None:
    response = await client.get(path)
    assert response.status_code == 422
    assert response.json() == {
        "detail": {
            "code": "invalid_request",
            "message": "Check the review ID and query parameters.",
        }
    }


async def test_concurrency_cap_returns_429_until_a_review_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()
    runs: list[str] = []

    async def fake_run(_graph, _store, _review_id, pr_url: str) -> None:
        runs.append(pr_url)
        await release.wait()

    monkeypatch.setattr(review_runner, "run_review", fake_run)
    monkeypatch.setattr(ReviewStore, "create", lambda _self, _url: uuid4())
    monkeypatch.setattr(ReviewStore, "fail_interrupted", lambda _self: 0)
    settings = _settings(max_concurrent_reviews=1)
    app = create_app(settings, llm_settings_path=_configured_llm(tmp_path / "llm.json", settings))

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            first = await http.post(ENDPOINT, json={"pr_url": PR_URL})
            assert first.status_code == 202
            assert first.json()["status"] == "pending"
            assert first.json()["pr_url"] == PR_URL

            busy = await http.post(ENDPOINT, json={"pr_url": PR_URL})
            assert (busy.status_code, busy.json()["detail"]["code"]) == (429, "review_busy")

            release.set()
            for _ in range(100):
                await asyncio.sleep(0.01)
                again = await http.post(ENDPOINT, json={"pr_url": PR_URL})
                if again.status_code == 202:
                    break
            assert again.status_code == 202
            await asyncio.sleep(0.05)  # Let the second review start before shutdown.
    assert runs == [PR_URL, PR_URL]


async def test_shutdown_cancels_running_reviews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fake_run(*_args: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(review_runner, "run_review", fake_run)
    monkeypatch.setattr(ReviewStore, "create", lambda _self, _url: uuid4())
    monkeypatch.setattr(ReviewStore, "fail_interrupted", lambda _self: 0)
    settings = _settings()
    app = create_app(settings, llm_settings_path=_configured_llm(tmp_path / "llm.json", settings))

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            assert (await http.post(ENDPOINT, json={"pr_url": PR_URL})).status_code == 202
            await asyncio.wait_for(started.wait(), timeout=5)

    assert cancelled.is_set()


def _client(app, host: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 123)), base_url="http://testserver"
    )


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Start reviews without a database or a real run."""
    runs: list[str] = []

    async def fake_run(_graph, _store, _review_id, pr_url: str) -> None:
        runs.append(pr_url)

    monkeypatch.setattr(review_runner, "run_review", fake_run)
    monkeypatch.setattr(ReviewStore, "create", lambda _self, _url: uuid4())
    monkeypatch.setattr(ReviewStore, "fail_interrupted", lambda _self: 0)
    return runs


async def test_reviews_are_local_only_by_default(tmp_path: Path, started: list[str]) -> None:
    settings = _settings()
    app = create_app(settings, llm_settings_path=_configured_llm(tmp_path / "llm.json", settings))
    async with app.router.lifespan_context(app), _client(app, "203.0.113.10") as remote:
        for response in (
            await remote.post(ENDPOINT, json={"pr_url": PR_URL}),
            await remote.get(ENDPOINT),
            await remote.get(f"{ENDPOINT}/{uuid4()}"),
        ):
            assert response.status_code == 403
            assert response.json()["detail"]["code"] == "reviews_local_only"
    async with app.router.lifespan_context(app), _client(app) as local:
        response = await local.post(
            ENDPOINT, json={"pr_url": PR_URL}, headers={"Origin": "https://evil.example"}
        )
        assert response.status_code == 403
        response = await local.post(
            ENDPOINT, json={"pr_url": PR_URL}, headers={"Origin": "http://localhost:5173"}
        )
        assert response.status_code == 202
        await asyncio.sleep(0)  # Let the review task start before shutdown.
    assert started == [PR_URL]


async def test_remote_reviews_can_be_enabled_and_are_rate_limited_per_client(
    tmp_path: Path, started: list[str]
) -> None:
    settings = _settings(allow_remote_reviews=True, review_rate_limit_per_hour=2)
    app = create_app(settings, llm_settings_path=_configured_llm(tmp_path / "llm.json", settings))
    async with app.router.lifespan_context(app):
        async with _client(app, "203.0.113.10") as first, _client(app, "203.0.113.11") as second:
            for _ in range(2):
                assert (await first.post(ENDPOINT, json={"pr_url": PR_URL})).status_code == 202
                await asyncio.sleep(0)  # Let the fake run finish and free its slot.
            limited = await first.post(ENDPOINT, json={"pr_url": PR_URL})
            assert limited.status_code == 429
            assert limited.json()["detail"]["code"] == "review_rate_limited"
            assert 3500 <= int(limited.headers["retry-after"]) <= 3600
            assert (await second.post(ENDPOINT, json={"pr_url": PR_URL})).status_code == 202
            await asyncio.sleep(0)  # Let the review task start before shutdown.
    assert len(started) == 3


async def test_requests_that_do_not_start_a_review_do_not_count(tmp_path: Path) -> None:
    app = create_app(_settings(review_rate_limit_per_hour=1), llm_settings_path=tmp_path / "x.json")
    async with app.router.lifespan_context(app), _client(app) as http:
        for _ in range(3):
            response = await http.post(ENDPOINT, json={"pr_url": PR_URL})
            assert response.json()["detail"]["code"] == "llm_not_configured"


async def test_trusted_local_networks_count_as_this_computer(
    tmp_path: Path, started: list[str]
) -> None:
    settings = _settings(trusted_local_networks="172.28.0.0/16")
    app = create_app(settings, llm_settings_path=_configured_llm(tmp_path / "llm.json", settings))
    async with app.router.lifespan_context(app):
        async with _client(app, "172.28.0.1") as docker_host, _client(app, "172.29.0.1") as other:
            assert (await docker_host.post(ENDPOINT, json={"pr_url": PR_URL})).status_code == 202
            await asyncio.sleep(0)
            assert (await docker_host.get("/api/v1/llm/configuration")).status_code == 200
            assert (await other.post(ENDPOINT, json={"pr_url": PR_URL})).status_code == 403
            assert (await other.get("/api/v1/llm/configuration")).status_code == 403
    assert started == [PR_URL]


async def test_llm_settings_file_location_comes_from_settings(tmp_path: Path) -> None:
    path = tmp_path / "data" / "llm.json"
    path.parent.mkdir()
    app = create_app(_settings(llm_settings_file=path))
    async with app.router.lifespan_context(app), _client(app) as http:
        response = await http.post(
            "/api/v1/llm/configuration",
            json={"provider": "openai", "model": "gpt-test", "api_key": "fake-key"},
        )
    assert response.status_code == 200
    assert path.exists()
