import os

# Set before any test imports backend: no Postgres, no managed guardrail.
os.environ["CHECKPOINTER"] = "memory"
os.environ.pop("BEDROCK_GUARDRAIL_ID", None)

import pytest  # noqa: E402

import guardrails  # noqa: E402
import llm  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """Every test starts with no model client and no Bedrock guardrail."""
    monkeypatch.setenv("CHECKPOINTER", "memory")
    monkeypatch.delenv("BEDROCK_GUARDRAIL_ID", raising=False)
    guardrails.bedrock_guardrail_from_env.cache_clear()
    llm.set_llm(None)
    yield
    llm.set_llm(None)
    guardrails.bedrock_guardrail_from_env.cache_clear()
