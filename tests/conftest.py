import os

# Set before anything imports tripmate: never read the developer's .env, and
# never reach AWS, Postgres or a real MCP server from a unit test.
os.environ["TRIPMATE_ENV_FILE"] = ""

import pytest  # noqa: E402

from tripmate import guardrails, llm, settings, tools  # noqa: E402

_CLEARED = (
    "APP_ENV",
    "AUTH_MODE",
    "BEDROCK_GUARDRAIL_ID",
    "BEDROCK_GUARDRAIL_VERSION",
    "CHECKPOINTER",
    "CRITIC_MAX_ROUNDS",
    "DATABASE_URL",
    "EXECUTOR",
    "GATEWAY_URL",
    "RUN_STORE",
    "RUNS_TABLE",
    "SQS_QUEUE_URL",
    "TOOLS_BACKEND",
    "QUOTA_RUNS_PER_DAY",
    "QUOTA_ACTIVE_RUNS",
    "MAX_CONCURRENT_RUNS",
    "TAVILY_API_KEY",
    "AVIATION_STACK_API_KEY",
    "AVIATIONSTACK_API_KEY",
    "OPENWEATHER_API_KEY",
    "COGNITO_USER_POOL_ID",
    "COGNITO_CLIENT_ID",
    "COGNITO_DOMAIN",
    "AGENTCORE_MEMORY_ID",
    "TRIPMATE_FAST_MODEL",
    "TRIPMATE_SMART_MODEL",
    "TRIPMATE_MAX_INPUT_CHARS",
    "LLM_BACKEND",
    "LLM_GATEWAY_URL",
    "LLM_GATEWAY_KEY",
)


def _reset() -> None:
    settings.get_settings.cache_clear()
    guardrails.configured_bedrock_guardrail.cache_clear()
    llm.set_llm(None)
    tools.set_tools(None)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """Every test starts from the local defaults, fake tools and no model client."""
    for name in _CLEARED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOOLS_BACKEND", "fake")
    monkeypatch.setenv("LOG_FORMAT", "text")
    _reset()
    yield
    _reset()
