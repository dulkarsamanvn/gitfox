"""Check provider review requests and responses with a mocked HTTP transport."""

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.integrations.llm_review import (
    ANTHROPIC_VERSION,
    estimate_input_tokens,
    generate_review,
    provider_schema,
)
from app.schemas.analysis import ReviewAnalysis
from app.services.llm_configuration import LlmConfigurationStore, LlmDraft, LlmError
from app.services.review_input import ReviewInput

pytestmark = pytest.mark.anyio
KEY = SecretStr("fake-provider-secret")
ANALYSIS = {
    "summary": "One issue in the selected change.",
    "findings": [
        {
            "severity": "high",
            "category": "bug",
            "file_path": "src/app.py",
            "line": 3,
            "title": "Off-by-one",
            "explanation": "The loop skips the last item.",
            "evidence": "+for i in range(len(items) - 1):",
            "suggestion": "Iterate over range(len(items)).",
            "confidence": "high",
        }
    ],
}
TEXT = json.dumps(ANALYSIS)


@pytest.fixture
def review() -> ReviewInput:
    return ReviewInput(
        system_prompt="system rules",
        user_content='{"files":[]}',
        response_schema=ReviewAnalysis.model_json_schema(),
    )


def _transport(
    handler: Callable[[httpx.Request], httpx.Response], seen: list[httpx.Request]
) -> httpx.MockTransport:
    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return httpx.MockTransport(record)


def _openai(content: object = TEXT, finish: str = "stop", refusal: object = None) -> dict:
    return {
        "choices": [
            {
                "finish_reason": finish,
                "message": {"role": "assistant", "content": content, "refusal": refusal},
            }
        ]
    }


def _anthropic(text: str = TEXT, stop: str = "end_turn") -> dict:
    return {
        "type": "message",
        "stop_reason": stop,
        "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}],
    }


def _gemini(text: str = TEXT, finish: str = "STOP") -> dict:
    return {
        "candidates": [
            {
                "finishReason": finish,
                "content": {"parts": [{"text": "plan", "thought": True}, {"text": text}]},
            }
        ]
    }


def test_provider_schema_inlines_refs_and_drops_unportable_keywords() -> None:
    schema = provider_schema(ReviewAnalysis.model_json_schema())
    allowed = {"type", "properties", "required", "additionalProperties", "items", "enum"}
    allowed |= {"anyOf", "description"}

    def keywords(node: object) -> set[str]:
        if isinstance(node, list):
            return set().union(*(keywords(item) for item in node))
        if not isinstance(node, dict):
            return set()
        found = set(node)
        for key, value in node.items():
            children = value.values() if key == "properties" else [value]
            found |= set().union(*(keywords(child) for child in children))
        return found

    assert keywords(schema) <= allowed
    finding = schema["properties"]["findings"]["items"]
    assert finding["additionalProperties"] is False
    assert finding["properties"]["severity"]["enum"][0] == "critical"
    assert finding["properties"]["severity"]["description"] == "Potential impact of the issue."
    assert set(finding["required"]) == set(finding["properties"])


async def test_openai_request_and_response(review: ReviewInput) -> None:
    seen: list[httpx.Request] = []
    transport = _transport(lambda _: httpx.Response(200, json=_openai()), seen)
    result = await generate_review("openai", "gpt-test", KEY, review, transport=transport)

    assert result == ReviewAnalysis.model_validate(ANALYSIS)
    request = seen[0]
    assert str(request.url) == "https://api.openai.com/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer fake-provider-secret"
    body = json.loads(request.content)
    assert body["model"] == "gpt-test"
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["response_format"]["json_schema"]["strict"] is True
    assert "temperature" not in body


async def test_anthropic_request_reads_only_text_blocks(review: ReviewInput) -> None:
    seen: list[httpx.Request] = []
    transport = _transport(lambda _: httpx.Response(200, json=_anthropic()), seen)
    result = await generate_review(
        "anthropic", "claude-test", KEY, review, max_tokens=4096, transport=transport
    )

    assert result.findings[0].file_path == "src/app.py"
    request = seen[0]
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == "fake-provider-secret"
    assert request.headers["anthropic-version"] == ANTHROPIC_VERSION
    body = json.loads(request.content)
    assert body["system"] == "system rules"
    assert body["max_tokens"] == 4096
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert not {"temperature", "top_p", "top_k", "thinking"} & body.keys()


async def test_gemini_request_skips_thought_parts(review: ReviewInput) -> None:
    seen: list[httpx.Request] = []
    transport = _transport(lambda _: httpx.Response(200, json=_gemini()), seen)
    result = await generate_review("gemini", "gemini-test", KEY, review, transport=transport)

    assert result.summary == ANALYSIS["summary"]
    request = seen[0]
    assert request.url.path == "/v1beta/models/gemini-test:generateContent"
    assert request.headers["x-goog-api-key"] == "fake-provider-secret"
    config = json.loads(request.content)["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert "$defs" not in json.dumps(config["responseJsonSchema"])


@pytest.mark.parametrize(
    ("provider", "payload", "code"),
    [
        ("openai", _openai(content=None, refusal="I can't help"), "llm_refused"),
        ("openai", _openai(finish="length"), "llm_output_truncated"),
        ("anthropic", _anthropic(stop="refusal"), "llm_refused"),
        ("anthropic", _anthropic(stop="max_tokens"), "llm_output_truncated"),
        ("gemini", _gemini(finish="SAFETY"), "llm_refused"),
        ("gemini", _gemini(finish="MAX_TOKENS"), "llm_output_truncated"),
        ("gemini", {"promptFeedback": {"blockReason": "SAFETY"}}, "llm_refused"),
    ],
)
async def test_refusals_and_truncation_are_reported(
    review: ReviewInput, provider: str, payload: dict, code: str
) -> None:
    transport = _transport(lambda _: httpx.Response(200, json=payload), [])
    with pytest.raises(LlmError) as error:
        await generate_review(provider, "model", KEY, review, transport=transport)
    assert error.value.code == code


@pytest.mark.parametrize(
    ("status", "code", "public_status"),
    [
        (400, "llm_request_rejected", 422),
        (401, "llm_auth_failed", 401),
        (403, "llm_access_denied", 403),
        (404, "llm_model_not_found", 422),
        (429, "llm_rate_limited", 429),
        (500, "llm_unavailable", 503),
        (529, "llm_unavailable", 503),
    ],
)
async def test_http_errors_are_sanitized(
    review: ReviewInput, status: int, code: str, public_status: int
) -> None:
    body = {"error": {"message": "echo fake-provider-secret"}}
    transport = _transport(lambda _: httpx.Response(status, json=body), [])
    with pytest.raises(LlmError) as error:
        await generate_review("openai", "model", KEY, review, transport=transport)
    assert (error.value.code, error.value.status) == (code, public_status)
    assert "fake-provider-secret" not in str(error.value)


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (_openai(content='{"summary": "x"}'), "invalid_review_output"),
        (_openai(content="not json"), "invalid_review_output"),
        (_openai(content=""), "llm_invalid_response"),
        ({"choices": []}, "llm_invalid_response"),
        ([], "llm_invalid_response"),
    ],
)
async def test_invalid_output_is_rejected_without_echoing_it(
    review: ReviewInput, payload: object, code: str
) -> None:
    transport = _transport(lambda _: httpx.Response(200, json=payload), [])
    with pytest.raises(LlmError) as error:
        await generate_review("openai", "model", KEY, review, transport=transport)
    assert error.value.code == code
    assert "summary" not in str(error.value)


async def test_non_json_body_and_oversized_response(review: ReviewInput) -> None:
    transport = _transport(lambda _: httpx.Response(200, text="<html>"), [])
    with pytest.raises(LlmError, match="unexpected") as error:
        await generate_review("openai", "model", KEY, review, transport=transport)
    assert error.value.code == "llm_invalid_response"

    huge = httpx.Response(200, content=b"x" * 2_097_153)
    with pytest.raises(LlmError) as error:
        await generate_review(
            "openai", "model", KEY, review, transport=_transport(lambda _: huge, [])
        )
    assert error.value.code == "llm_invalid_response"


async def test_timeouts_and_network_errors(review: ReviewInput) -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    with pytest.raises(LlmError) as error:
        await generate_review("openai", "m", KEY, review, transport=_transport(timeout, []))
    assert (error.value.code, error.value.status) == ("llm_timeout", 504)

    with pytest.raises(LlmError) as error:
        await generate_review("openai", "m", KEY, review, transport=_transport(offline, []))
    assert (error.value.code, error.value.status) == ("llm_unavailable", 503)


async def test_redirects_are_not_followed(review: ReviewInput) -> None:
    seen: list[httpx.Request] = []
    redirect = httpx.Response(307, headers={"location": "https://example.com/steal"})
    with pytest.raises(LlmError) as error:
        await generate_review(
            "openai", "m", KEY, review, transport=_transport(lambda _: redirect, seen)
        )
    assert error.value.code == "llm_unavailable"
    assert len(seen) == 1


def test_active_configuration_resolves_saved_profile(tmp_path: Path) -> None:
    settings = Settings(_env_file=None)
    store = LlmConfigurationStore(settings, tmp_path / "settings.json")
    with pytest.raises(LlmError) as error:
        store.active()
    assert error.value.code == "llm_not_configured"

    store.save(LlmDraft(provider="anthropic", model="claude-test", api_key="fake-key"))
    provider, model, key = store.active()
    assert (provider, model, key.get_secret_value()) == ("anthropic", "claude-test", "fake-key")


def test_active_configuration_requires_a_key(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, openai_model="gpt-test")
    store = LlmConfigurationStore(settings, tmp_path / "settings.json")
    with pytest.raises(LlmError) as error:
        store.active()
    assert error.value.code == "llm_key_missing"


def test_input_estimate_counts_prompt_diff_and_schema(review: ReviewInput) -> None:
    small = estimate_input_tokens(review)
    larger = review.model_copy(update={"user_content": review.user_content + "x" * 3000})
    assert estimate_input_tokens(larger) == small + 1000
    assert small > len(review.system_prompt) // 3  # Schema is included.


async def test_over_budget_input_is_refused_before_any_request(review: ReviewInput) -> None:
    seen: list[httpx.Request] = []
    transport = _transport(lambda _: httpx.Response(200, json=_openai()), seen)
    budget = estimate_input_tokens(review)

    with pytest.raises(LlmError) as error:
        await generate_review(
            "openai", "m", KEY, review, max_input_tokens=budget - 1, transport=transport
        )
    assert (error.value.code, error.value.status) == ("llm_input_too_large", 422)
    assert seen == []

    await generate_review("openai", "m", KEY, review, max_input_tokens=budget, transport=transport)
    assert len(seen) == 1
