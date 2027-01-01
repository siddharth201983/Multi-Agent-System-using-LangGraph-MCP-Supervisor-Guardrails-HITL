"""GatewayLLM: the Plan A client that reaches Claude through the private LiteLLM gateway.

The HTTP layer is replaced with httpx2.MockTransport (anthropic 2.x is built on
httpx2, not httpx), so these tests need no gateway, no network and no AWS. The reply shapes and headers match what the
2027-01-01 spike recorded from LiteLLM 1.110.4.
"""

import asyncio
import json

import anthropic
import httpx2
import pytest

from tripmate.llm import BedrockLLM, GatewayLLM, LLMBudgetExhausted, LLMError, LLMKeyRejected, LLMUnavailable, make_llm
from tripmate.routing import ROUTE_TOOL
from tripmate.settings import Settings

KEY = "sk-test-worker-key-0000"
SONNET = "bedrock/us.anthropic.claude-sonnet-4-6"
HAIKU = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"
TOOL_INPUT = {
    "selected_agents": ["flight_agent", "itinerary_agent"],
    "trip_constraints": {
        "destination": "Tokyo",
        "origin": "Sydney",
        "duration": "5 days",
        "budget": "3000 AUD",
        "travel_style": "relaxed",
        "special_preferences": [],
    },
    "reasoning": "Needs flights and an itinerary.",
}


def _reply(content, *, group="smart", name=SONNET, fallbacks="0", stop="end_turn"):
    body = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "upstream-echo",
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 321, "output_tokens": 45},
    }
    headers = {"x-litellm-model-group": group, "x-litellm-model-name": name, "x-litellm-attempted-fallbacks": fallbacks}
    return httpx2.Response(200, json=body, headers=headers)


def _error(status, error_type, message, litellm_type):
    body = {"type": "error", "error": {"type": error_type, "message": message, "litellm_error_type": litellm_type}}
    return httpx2.Response(status, json=body)


def _gateway(handler):
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    client = anthropic.AsyncAnthropic(base_url="http://gateway.test:4000", api_key=KEY, http_client=http, max_retries=0)
    return GatewayLLM(client=client)


def test_make_llm_defaults_to_bedrock():
    assert isinstance(make_llm(Settings(_env_file=None)), BedrockLLM)


def test_make_llm_gateway_mode():
    settings = Settings(
        _env_file=None, llm_backend="gateway", llm_gateway_url="http://litellm.tripmate.local:4000", llm_gateway_key=KEY
    )
    assert isinstance(make_llm(settings), GatewayLLM)


def test_gateway_sends_alias_key_and_forced_tool():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return _reply(
            [{"type": "tool_use", "id": "toolu_1", "name": "route_request", "input": TOOL_INPUT}], stop="tool_use"
        )

    gateway = _gateway(handler)
    result = asyncio.run(gateway.complete_tool("Route it.", "5 days in Tokyo", tool=ROUTE_TOOL, model="smart"))

    assert seen["path"] == "/v1/messages"
    assert seen["auth"] == f"Bearer {KEY}"  # anthropic 2.x sends api_key as a Bearer token; LiteLLM accepts it
    assert seen["body"]["model"] == "smart"
    assert seen["body"]["tool_choice"] == {"type": "tool", "name": "route_request"}
    assert [t["name"] for t in seen["body"]["tools"]] == ["route_request"]
    assert result.tool_input == TOOL_INPUT
    assert result.model == "us.anthropic.claude-sonnet-4-6"  # the real model, so cost estimates still work
    assert result.fallback_from is None
    assert (result.input_tokens, result.output_tokens) == (321, 45)
    usage = [(r.model, r.input_tokens, r.output_tokens) for r in gateway.tracker.snapshot()]
    assert usage == [("us.anthropic.claude-sonnet-4-6", 321, 45)]  # one call, recorded for the usage report


def test_gateway_fallback_reported():
    def handler(request):
        return _reply([{"type": "text", "text": "A draft itinerary."}], group="fast", name=HAIKU, fallbacks="1")

    result = asyncio.run(_gateway(handler).complete("Draft it.", "5 days in Tokyo", model="smart"))

    assert result.text == "A draft itinerary."
    assert result.fallback_from == "smart"
    assert result.model == "us.anthropic.claude-haiku-4-5-20251001-v1:0"


@pytest.mark.parametrize("status", [429, 500, 503])
def test_gateway_429_and_5xx_are_unavailable(status):
    def handler(request):
        return httpx2.Response(status, json={"error": {"message": "busy"}})

    with pytest.raises(LLMUnavailable):
        asyncio.run(_gateway(handler).complete("s", "p", model="smart"))


def test_gateway_401_is_clear_error():
    def handler(request):
        return _error(
            401, "authentication_error", "Authentication Error, Invalid API key provided.", "token_not_found_in_db"
        )

    with pytest.raises(LLMError) as info:
        asyncio.run(_gateway(handler).complete("s", "p", model="smart"))

    assert isinstance(info.value, LLMKeyRejected) and not isinstance(info.value, LLMUnavailable)
    assert "rejected the key" in str(info.value)
    assert "sk-" not in str(info.value)


def test_gateway_budget_exceeded_is_not_unavailable():
    def handler(request):
        return _error(
            422,
            "invalid_request_error",
            "Budget has been exceeded! Key=tripmate-worker (sk-...z7OA) Current cost: 5.01, Max budget: 5.0",
            "budget_exceeded",
        )

    with pytest.raises(LLMError) as info:
        asyncio.run(_gateway(handler).complete("s", "p", model="smart"))

    assert isinstance(info.value, LLMBudgetExhausted) and not isinstance(info.value, LLMUnavailable)
    assert "budget exhausted" in str(info.value)
    assert "sk-" not in str(info.value)  # the gateway's text carries a key tail: never pass it on


def test_gateway_mode_skips_in_app_fallback():
    calls = []

    def handler(request):
        calls.append(json.loads(request.content)["model"])
        return httpx2.Response(503, json={"error": {"message": "both models down"}})

    with pytest.raises(LLMUnavailable):
        asyncio.run(_gateway(handler).complete("s", "p", model="smart", fallback_model="fast"))

    assert calls == ["smart"]  # the gateway's router already tried the fallback


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"llm_backend": "gateway"}, "LLM_GATEWAY_URL"),
        (
            {"llm_backend": "gateway", "llm_gateway_url": "ftp://litellm:4000", "llm_gateway_key": KEY},
            "LLM_GATEWAY_URL",
        ),
        ({"llm_backend": "gateway", "llm_gateway_url": "http://litellm:4000"}, "LLM_GATEWAY_KEY"),
    ],
)
def test_settings_gateway_requires_url_and_key(overrides, message):
    with pytest.raises(ValueError, match=message):
        Settings(_env_file=None, **overrides)


def test_make_llm_builds_the_gateway_client_with_one_retry_and_the_apps_timeout():
    settings = Settings(
        _env_file=None,
        llm_backend="gateway",
        llm_gateway_url="http://litellm.tripmate.local:4000",
        llm_gateway_key=KEY,
        llm_timeout_s=180,
    )
    client = make_llm(settings)._get_client()
    assert client.max_retries == 1  # the gateway retries too: one SDK retry at most
    assert client.timeout == 180
    assert str(client.base_url).rstrip("/") == "http://litellm.tripmate.local:4000"


def test_fallback_reported_from_the_model_group_alone():
    def handler(request):
        return _reply([{"type": "text", "text": "draft"}], group="fast", name=HAIKU, fallbacks="0")

    assert asyncio.run(_gateway(handler).complete("s", "p", model="smart")).fallback_from == "smart"


def test_fallback_reported_from_the_attempt_count_alone():
    def handler(request):
        return _reply([{"type": "text", "text": "draft"}], group="smart", name=SONNET, fallbacks="1")

    assert asyncio.run(_gateway(handler).complete("s", "p", model="smart")).fallback_from == "smart"
