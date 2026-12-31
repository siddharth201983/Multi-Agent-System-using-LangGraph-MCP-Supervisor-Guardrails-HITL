"""Claude on Amazon Bedrock behind one small async interface.

Every model call in TripMate goes through ``complete()`` or ``complete_tool()``
so that:

* the provider and model IDs live in one place (settings, no code change),
* each call records latency and token usage, which the API and the evals read,
* a throttled or overloaded model can fall back to a second model,
* tests and the eval dry-run can swap in a fake with the same methods.

The client is async (``AsyncAnthropicBedrock``): while one call waits for
Bedrock, the event loop runs the other agents' calls.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from tripmate.settings import get_settings

log = logging.getLogger("tripmate.llm")

# USD per million tokens (input, output), matched by a substring of the model
# ID. Estimates for reporting only: check the Amazon Bedrock pricing page for
# your region before quoting a cost.
PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "haiku-4-5": (1.00, 5.00),
    "sonnet-4-6": (3.00, 15.00),
}


class LLMError(RuntimeError):
    """A model call failed."""


class LLMRefusal(LLMError):
    """The model declined to answer (stop_reason == "refusal")."""


class LLMUnavailable(LLMError):
    """Throttled, overloaded or timed out even after the SDK's own retries.

    This is the one failure where trying a different model makes sense.
    """


@dataclass(frozen=True)
class LLMResult:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_s: float
    stop_reason: str | None = None
    tool_input: dict[str, Any] | None = None
    fallback_from: str | None = None  # the model that failed, when a fallback answered


class SupportsComplete(Protocol):
    async def complete(
        self,
        system: str,
        prompt: str,
        *,
        model: str | None = None,
        max_tokens: int = 1024,
        fallback_model: str | None = None,
    ) -> LLMResult: ...

    async def complete_tool(
        self,
        system: str,
        prompt: str,
        *,
        tool: dict[str, Any],
        model: str | None = None,
        max_tokens: int = 1024,
    ) -> LLMResult: ...


def fast_model() -> str:
    return get_settings().fast_model


def smart_model() -> str:
    return get_settings().smart_model


def price_for(model_id: str) -> tuple[float, float] | None:
    for key, price in PRICES_PER_MTOK.items():
        if key in model_id:
            return price
    return None


def estimate_cost_usd(result: LLMResult) -> float | None:
    price = price_for(result.model)
    if price is None:
        return None
    price_in, price_out = price
    return (result.input_tokens * price_in + result.output_tokens * price_out) / 1_000_000


@dataclass
class UsageTracker:
    """Thread-safe log of every model call; the eval runner reads it."""

    calls: list[LLMResult] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, result: LLMResult) -> None:
        with self._lock:
            self.calls.append(result)

    def reset(self) -> None:
        with self._lock:
            self.calls.clear()

    def snapshot(self) -> list[LLMResult]:
        with self._lock:
            return list(self.calls)


def summarise_usage(results: list[LLMResult]) -> dict[str, Any]:
    """Totals per model plus an estimated cost, for reports."""
    per_model: dict[str, dict[str, Any]] = {}
    total_cost = 0.0
    cost_known = True
    for result in results:
        row = per_model.setdefault(result.model, {"calls": 0, "input_tokens": 0, "output_tokens": 0})
        row["calls"] += 1
        row["input_tokens"] += result.input_tokens
        row["output_tokens"] += result.output_tokens
        cost = estimate_cost_usd(result)
        if cost is None:
            cost_known = False
        else:
            total_cost += cost
    return {
        "per_model": per_model,
        "calls": len(results),
        "input_tokens": sum(r.input_tokens for r in results),
        "output_tokens": sum(r.output_tokens for r in results),
        "estimated_cost_usd": round(total_cost, 6) if cost_known else None,
    }


def _is_unavailable(exc: BaseException) -> bool:
    """429, 5xx (including 529 overloaded), timeouts and connection errors."""
    import anthropic

    if isinstance(exc, (anthropic.APITimeoutError, anthropic.APIConnectionError)):
        return True
    if isinstance(exc, anthropic.APIStatusError):
        return exc.status_code == 429 or exc.status_code >= 500
    return False


class BedrockLLM:
    """Calls Claude through the Anthropic SDK's async Bedrock client."""

    def __init__(
        self,
        *,
        region: str | None = None,
        client: Any = None,
        tracker: UsageTracker | None = None,
        timeout_s: float | None = None,
        max_retries: int | None = None,
    ) -> None:
        settings = get_settings()
        self._region = region or settings.aws_region
        self._client = client
        self._timeout_s = timeout_s if timeout_s is not None else settings.llm_timeout_s
        self._max_retries = max_retries if max_retries is not None else settings.llm_max_retries
        self.tracker = tracker or UsageTracker()

    def _get_client(self) -> Any:
        if self._client is None:
            # Imported here so tests and the eval dry-run never need AWS.
            from anthropic import AsyncAnthropicBedrock

            # Credentials come from the normal AWS chain: AWS_PROFILE, env vars,
            # SSO or an attached role. Nothing is read from code or prompts.
            # The SDK retries 429/5xx with backoff before raising.
            self._client = AsyncAnthropicBedrock(
                aws_region=self._region, max_retries=self._max_retries, timeout=self._timeout_s
            )
        return self._client

    async def _create(self, model: str, **kwargs: Any) -> tuple[Any, float]:
        start = time.perf_counter()
        try:
            response = await self._get_client().messages.create(model=model, **kwargs)
        except Exception as exc:
            error = f"{model} call failed: {type(exc).__name__}: {exc}"
            if _is_unavailable(exc):
                raise LLMUnavailable(error) from exc
            raise LLMError(error) from exc
        return response, time.perf_counter() - start

    def _result(self, response: Any, model: str, latency_s: float, **extra: Any) -> LLMResult:
        text = "".join(block.text for block in response.content if getattr(block, "type", "") == "text").strip()
        result = LLMResult(
            text=text,
            model=model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            latency_s=latency_s,
            stop_reason=response.stop_reason,
            **extra,
        )
        self.tracker.record(result)
        if response.stop_reason == "refusal":
            raise LLMRefusal(f"{model} declined the request")
        return result

    async def complete(
        self,
        system: str,
        prompt: str,
        *,
        model: str | None = None,
        max_tokens: int = 1024,
        fallback_model: str | None = None,
    ) -> LLMResult:
        model = model or smart_model()
        kwargs = {
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }
        try:
            response, latency = await self._create(model, **kwargs)
            return self._result(response, model, latency)
        except LLMUnavailable as exc:
            if not fallback_model or fallback_model == model:
                raise
            # The backup chef: the answer still arrives, from a smaller model,
            # and the result says so (the UI labels it).
            log.warning(
                "model_fallback", extra={"from_model": model, "to_model": fallback_model, "reason": str(exc)[:200]}
            )
            response, latency = await self._create(fallback_model, **kwargs)
            return self._result(response, fallback_model, latency, fallback_from=model)

    async def complete_tool(
        self,
        system: str,
        prompt: str,
        *,
        tool: dict[str, Any],
        model: str | None = None,
        max_tokens: int = 1024,
    ) -> LLMResult:
        """Structured output: the model must answer by calling ``tool``.

        Forcing the tool means the reply is always a JSON object shaped by the
        tool's input schema, instead of free text we hope parses.
        """
        model = model or fast_model()
        response, latency = await self._create(
            model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            tools=[tool],
            tool_choice={"type": "tool", "name": tool["name"]},
        )
        tool_input = next(
            (
                block.input
                for block in response.content
                if getattr(block, "type", "") == "tool_use" and getattr(block, "name", "") == tool["name"]
            ),
            None,
        )
        result = self._result(response, model, latency)
        if not isinstance(tool_input, dict):
            raise LLMError(f"{model} did not call the {tool['name']} tool")
        return dataclasses.replace(result, tool_input=tool_input)


def parse_json_object(text: str) -> dict[str, Any]:
    """Return the JSON object in a model reply, tolerating text around it."""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end < start:
        raise ValueError("The model did not return a JSON object.")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("The model's JSON is not an object.")
    return data


_llm: SupportsComplete | None = None
_llm_lock = threading.Lock()


def get_llm() -> SupportsComplete:
    global _llm
    with _llm_lock:
        if _llm is None:
            _llm = BedrockLLM()
        return _llm


def set_llm(llm: SupportsComplete | None) -> None:
    """Swap the process-wide model client (tests and the eval dry-run)."""
    global _llm
    with _llm_lock:
        _llm = llm
