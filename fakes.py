"""Test doubles shared by the unit tests and ``evals/run_evals.py --dry-run``.

Nothing here touches the network: replies come from a Python function, so
tests can make the "model" agree, refuse, time out or talk nonsense on demand.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from llm import LLMResult

Responder = Callable[[str, str, "str | None"], "str | BaseException"]


class ScriptedLLM:
    """Same ``complete()`` method as BedrockLLM; replies from ``responder``.

    ``responder(system, prompt, model)`` returns the reply text, or an exception
    instance to raise instead.
    """

    def __init__(self, responder: Responder) -> None:
        self.responder = responder
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        system: str,
        prompt: str,
        *,
        model: str | None = None,
        max_tokens: int = 1024,
    ) -> LLMResult:
        self.calls.append(
            {"system": system, "prompt": prompt, "model": model, "max_tokens": max_tokens}
        )
        reply = self.responder(system, prompt, model)
        if isinstance(reply, BaseException):
            raise reply
        return LLMResult(
            text=reply,
            model=model or "fake-model",
            input_tokens=max(1, len(system + prompt) // 4),
            output_tokens=max(1, len(reply) // 4),
            latency_s=0.0,
            stop_reason="end_turn",
        )


def sequence(replies: Iterable[str | BaseException]) -> Responder:
    """A responder that returns the given replies in order."""
    iterator = iter(replies)

    def responder(system: str, prompt: str, model: str | None) -> str | BaseException:
        return next(iterator)

    return responder


class FakeGuardrailClient:
    """Stands in for boto3's bedrock-runtime client in ApplyGuardrail tests."""

    def __init__(self, action: str = "NONE", replacement: str = "", error: Exception | None = None):
        self.action = action
        self.replacement = replacement
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def apply_guardrail(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        outputs = [{"text": self.replacement}] if self.replacement else []
        return {"action": self.action, "outputs": outputs}
