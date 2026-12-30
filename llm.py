"""Claude on Amazon Bedrock behind one small interface.

Every model call in TripMate goes through ``complete()`` so that:

* the provider and model IDs live in one place (env vars, no code change),
* each call records latency and token usage, which the API and the evals read,
* tests and the eval dry-run can swap in a fake with the same method.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

# Two tiers. The fast model handles short classification and routing calls; the
# smart model writes the long itinerary text. Both IDs are cross-region
# inference profiles (the "us." prefix), which Bedrock needs for these models.
FAST_MODEL = os.getenv(
    "TRIPMATE_FAST_MODEL", "us.anthropic.claude-haiku-4-5-20251001-v1:0"
)
SMART_MODEL = os.getenv("TRIPMATE_SMART_MODEL", "us.anthropic.claude-sonnet-4-6")
AWS_REGION = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1"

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


@dataclass(frozen=True)
class LLMResult:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_s: float
    stop_reason: str | None = None


class SupportsComplete(Protocol):
    def complete(
        self,
        system: str,
        prompt: str,
        *,
        model: str | None = None,
        max_tokens: int = 1024,
    ) -> LLMResult: ...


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
        row = per_model.setdefault(
            result.model, {"calls": 0, "input_tokens": 0, "output_tokens": 0}
        )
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


class BedrockLLM:
    """Calls Claude through the Anthropic SDK's Bedrock client."""

    def __init__(
        self,
        *,
        region: str = AWS_REGION,
        client: Any = None,
        tracker: UsageTracker | None = None,
        max_retries: int = 3,
    ) -> None:
        self._region = region
        self._client = client
        self._max_retries = max_retries
        self.tracker = tracker or UsageTracker()

    def _get_client(self) -> Any:
        if self._client is None:
            # Imported here so tests and the eval dry-run never need AWS.
            from anthropic import AnthropicBedrock

            # Credentials come from the normal AWS chain: AWS_PROFILE, env vars,
            # SSO or an attached role. Nothing is read from code or prompts.
            self._client = AnthropicBedrock(
                aws_region=self._region, max_retries=self._max_retries
            )
        return self._client

    def complete(
        self,
        system: str,
        prompt: str,
        *,
        model: str | None = None,
        max_tokens: int = 1024,
    ) -> LLMResult:
        model = model or SMART_MODEL
        start = time.perf_counter()
        try:
            response = self._get_client().messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": prompt}],
            )
        except Exception as exc:  # the SDK already retried throttling and 5xx
            raise LLMError(f"{model} call failed: {type(exc).__name__}: {exc}") from exc

        text = "".join(
            block.text for block in response.content if getattr(block, "type", "") == "text"
        ).strip()
        result = LLMResult(
            text=text,
            model=model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            latency_s=time.perf_counter() - start,
            stop_reason=response.stop_reason,
        )
        self.tracker.record(result)
        if response.stop_reason == "refusal":
            raise LLMRefusal(f"{model} declined the request")
        return result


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
