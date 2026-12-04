"""Generate structured review analysis from fixed provider endpoints."""

import asyncio
import json
import math
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from app.schemas.analysis import InvalidReviewOutput, ReviewAnalysis, parse_review_analysis
from app.services.llm_configuration import LlmError, Provider
from app.services.review_input import ReviewInput

ANTHROPIC_VERSION = "2026-10-21"
# Conservative characters-per-token for code and JSON; real tokenizers usually
# produce fewer tokens, so the estimate errs toward refusing large requests.
CHARS_PER_TOKEN = 3
_MAX_RESPONSE_BYTES = 2_097_152
_SCHEMA_NAME = "review_analysis"
# Keywords every provider's structured-output mode accepts. Length, count, and range
# limits are dropped from the provider copy and still enforced by ReviewAnalysis.
_SCHEMA_KEYS = {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "anyOf",
    "description",
}
_STATUS_ERRORS: dict[int, tuple[str, str, int]] = {
    400: (
        "llm_request_rejected",
        "The provider rejected the review request. Check the model settings.",
        422,
    ),
    401: ("llm_auth_failed", "The provider rejected the API key.", 401),
    403: ("llm_access_denied", "This key does not have access to the selected model.", 403),
    404: (
        "llm_model_not_found",
        "The model was not found or is not available to this key.",
        422,
    ),
    413: ("llm_request_too_large", "The review request is too large for the provider.", 422),
    429: ("llm_rate_limited", "The provider rate limit was reached. Try again later.", 429),
}


def provider_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Inline local $refs and keep only portable keywords."""
    definitions = schema.get("$defs", {})

    def convert(node: Any, depth: int = 0) -> Any:
        if depth > 32:
            raise ValueError("Schema nesting is too deep")
        if isinstance(node, list):
            return [convert(item, depth + 1) for item in node]
        if not isinstance(node, Mapping):
            return node
        if "$ref" in node:
            reference = node["$ref"]
            prefix = "#/$defs/"
            if not isinstance(reference, str) or not reference.startswith(prefix):
                raise ValueError("Only local schema references are supported")
            resolved = dict(convert(definitions[reference.removeprefix(prefix)], depth + 1))
            if "description" in node:
                resolved["description"] = node["description"]
            return resolved
        result: dict[str, Any] = {}
        for key, value in node.items():
            if key not in _SCHEMA_KEYS:
                continue
            if key == "properties":
                result[key] = {name: convert(item, depth + 1) for name, item in value.items()}
            else:
                result[key] = convert(value, depth + 1)
        return result

    return convert(schema)


def estimate_input_tokens(review: ReviewInput) -> int:
    """Upper-bound estimate of prompt, diff, and schema tokens, without a tokenizer."""
    schema = json.dumps(provider_schema(review.response_schema), separators=(",", ":"))
    chars = len(review.system_prompt) + len(review.user_content) + len(schema)
    return math.ceil(chars / CHARS_PER_TOKEN)


def _request(
    provider: Provider, model: str, key: SecretStr, review: ReviewInput, max_tokens: int
) -> tuple[str, dict[str, str], dict[str, Any]]:
    schema = provider_schema(review.response_schema)
    headers = {"Accept": "application/json", "User-Agent": "GitFox"}
    secret = key.get_secret_value()
    if provider == "openai":
        headers["Authorization"] = f"Bearer {secret}"
        return (
            "https://api.openai.com/v1/chat/completions",
            headers,
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": review.system_prompt},
                    {"role": "user", "content": review.user_content},
                ],
                "max_completion_tokens": max_tokens,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": _SCHEMA_NAME, "strict": True, "schema": schema},
                },
            },
        )
    if provider == "anthropic":
        headers.update({"x-api-key": secret, "anthropic-version": ANTHROPIC_VERSION})
        return (
            "https://api.anthropic.com/v1/messages",
            headers,
            {
                "model": model,
                "max_tokens": max_tokens,
                "system": review.system_prompt,
                "messages": [{"role": "user", "content": review.user_content}],
                "output_config": {"format": {"type": "json_schema", "schema": schema}},
            },
        )
    if provider == "gemini":
        headers["x-goog-api-key"] = secret
        return (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{quote(model, safe='')}:generateContent",
            headers,
            {
                "systemInstruction": {"parts": [{"text": review.system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": review.user_content}]}],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "responseJsonSchema": schema,
                    "maxOutputTokens": max_tokens,
                },
            },
        )
    raise LlmError("llm_invalid_provider", "Choose a supported provider.")


def _refused() -> LlmError:
    return LlmError("llm_refused", "The provider declined to review these changes.", 422)


def _truncated() -> LlmError:
    return LlmError(
        "llm_output_truncated", "The provider stopped before completing the review.", 502
    )


def _text(provider: Provider, data: Any) -> str:
    """Return the JSON text, or raise a safe error for refusals and truncation."""
    if not isinstance(data, dict):
        raise ValueError
    if provider == "openai":
        choice = data["choices"][0]
        message = choice["message"]
        if message.get("refusal"):
            raise _refused()
        if choice.get("finish_reason") == "length":
            raise _truncated()
        if choice.get("finish_reason") == "content_filter":
            raise _refused()
        content = message["content"]
    elif provider == "anthropic":
        stop_reason = data.get("stop_reason")
        if stop_reason == "refusal":
            raise _refused()
        if stop_reason == "max_tokens":
            raise _truncated()
        # Thinking blocks may precede the answer; only text blocks carry the JSON.
        texts = [block["text"] for block in data["content"] if block.get("type") == "text"]
        content = "".join(texts)
    else:
        if data.get("promptFeedback", {}).get("blockReason"):
            raise _refused()
        candidate = data["candidates"][0]
        finish = candidate.get("finishReason")
        if finish == "MAX_TOKENS":
            raise _truncated()
        if finish in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}:
            raise _refused()
        parts = candidate["content"]["parts"]
        content = "".join(part["text"] for part in parts if not part.get("thought"))
    if not isinstance(content, str) or not content:
        raise ValueError
    return content


async def generate_review(
    provider: Provider,
    model: str,
    key: SecretStr,
    review: ReviewInput,
    *,
    max_tokens: int = 16_000,
    max_input_tokens: int = 16_000,
    timeout_seconds: float = 180,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ReviewAnalysis:
    """Send one review request; errors never include provider text or the key.

    Requests whose estimated input exceeds max_input_tokens are refused before
    any network call, so one review costs at most about max_input_tokens input
    plus max_tokens output."""
    if estimate_input_tokens(review) > max_input_tokens:
        raise LlmError(
            "llm_input_too_large",
            "The selected changes exceed the review token budget.",
            422,
        )
    url, headers, body = _request(provider, model, key, review, max_tokens)
    try:
        async with asyncio.timeout(timeout_seconds):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(timeout_seconds, connect=10),
                follow_redirects=False,
                trust_env=False,
                transport=transport,
            ) as client:
                async with client.stream("POST", url, headers=headers, json=body) as response:
                    if response.status_code != 200:
                        code, message, status = _STATUS_ERRORS.get(
                            response.status_code,
                            (
                                "llm_unavailable",
                                "The provider could not complete the review.",
                                503,
                            ),
                        )
                        raise LlmError(code, message, status)
                    payload = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(payload) + len(chunk) > _MAX_RESPONSE_BYTES:
                            raise ValueError
                        payload.extend(chunk)
        text = _text(provider, json.loads(payload))
        return parse_review_analysis(text)
    except LlmError:
        raise
    except (TimeoutError, httpx.TimeoutException):
        raise LlmError("llm_timeout", "The provider review request timed out.", 504) from None
    except httpx.RequestError:
        raise LlmError(
            "llm_unavailable", "Could not reach the provider. Try again later.", 503
        ) from None
    except InvalidReviewOutput as exc:
        raise LlmError(exc.code, str(exc), 502) from None
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        raise LlmError(
            "llm_invalid_response", "The provider returned an unexpected review response.", 502
        ) from None
