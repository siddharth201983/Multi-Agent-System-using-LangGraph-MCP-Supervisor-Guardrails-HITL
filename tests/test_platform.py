"""The LLM client, settings validation and JSON logs."""

import asyncio
import json
import logging
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from tripmate.llm import BedrockLLM, LLMError, LLMRefusal, LLMUnavailable
from tripmate.logs import JsonFormatter, bind_run, owner_hash
from tripmate.settings import Settings

# ---------- LLM client ----------


def response(text="hi", stop="end_turn", tool=None):
    content = [SimpleNamespace(type="text", text=text)]
    if tool is not None:
        content.append(SimpleNamespace(type="tool_use", name=tool[0], input=tool[1]))
    return SimpleNamespace(content=content, usage=SimpleNamespace(input_tokens=10, output_tokens=5), stop_reason=stop)


def status_error(code):
    request = httpx.Request("POST", "https://bedrock.example")
    return anthropic.APIStatusError("boom", response=httpx.Response(code, request=request), body=None)


class FakeMessages:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        result = self.behaviour(kwargs)
        if isinstance(result, BaseException):
            raise result
        return result


def bedrock(behaviour):
    messages = FakeMessages(behaviour)
    return BedrockLLM(client=SimpleNamespace(messages=messages)), messages


def test_throttled_model_falls_back_and_records_it():
    llm, messages = bedrock(lambda kw: status_error(429) if kw["model"] == "smart" else response("from fast"))
    result = asyncio.run(llm.complete("sys", "prompt", model="smart", fallback_model="fast"))
    assert result.text == "from fast" and result.model == "fast" and result.fallback_from == "smart"
    assert [c["model"] for c in messages.calls] == ["smart", "fast"]


def test_overloaded_model_also_falls_back():
    llm, _ = bedrock(lambda kw: status_error(529) if kw["model"] == "smart" else response())
    assert asyncio.run(llm.complete("s", "p", model="smart", fallback_model="fast")).fallback_from == "smart"


def test_a_bad_request_does_not_fall_back():
    llm, messages = bedrock(lambda kw: status_error(400))
    with pytest.raises(LLMError) as info:
        asyncio.run(llm.complete("s", "p", model="smart", fallback_model="fast"))
    assert not isinstance(info.value, LLMUnavailable)
    assert len(messages.calls) == 1


def test_refusal_raises():
    llm, _ = bedrock(lambda kw: response(stop="refusal"))
    with pytest.raises(LLMRefusal):
        asyncio.run(llm.complete("s", "p", model="m"))


def test_complete_tool_forces_the_tool_and_returns_its_input():
    tool = {"name": "route_request", "input_schema": {"type": "object"}}
    llm, messages = bedrock(lambda kw: response("", tool=("route_request", {"selected_agents": ["hotel_agent"]})))
    result = asyncio.run(llm.complete_tool("s", "p", tool=tool, model="fast"))
    assert result.tool_input == {"selected_agents": ["hotel_agent"]}
    assert messages.calls[0]["tool_choice"] == {"type": "tool", "name": "route_request"}


def test_complete_tool_without_a_tool_call_is_an_error():
    llm, _ = bedrock(lambda kw: response("I'd rather chat"))
    with pytest.raises(LLMError):
        asyncio.run(llm.complete_tool("s", "p", tool={"name": "t", "input_schema": {}}, model="fast"))


# ---------- settings ----------


def test_local_defaults_are_valid():
    settings = Settings(_env_file=None)
    assert settings.checkpointer == "memory" and settings.auth_mode == "dev"


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"checkpointer": "postgres"}, "CHECKPOINTER=postgres"),
        ({"checkpointer": "agentcore"}, "AGENTCORE_MEMORY_ID"),
        ({"run_store": "dynamodb"}, "RUNS_TABLE"),
        ({"executor": "sqs"}, "SQS_QUEUE_URL"),
        ({"tools_backend": "gateway", "gateway_url": "http://insecure"}, "GATEWAY_URL"),
        ({"auth_mode": "cognito"}, "COGNITO_USER_POOL_ID"),
        ({"bedrock_guardrail_id": "gr", "bedrock_guardrail_version": "latest"}, "BEDROCK_GUARDRAIL_VERSION"),
    ],
)
def test_contradictory_settings_fail_at_startup(overrides, message):
    with pytest.raises(ValueError, match=message):
        Settings(_env_file=None, **overrides)


def test_production_refuses_developer_defaults():
    with pytest.raises(ValueError) as info:
        Settings(_env_file=None, app_env="prod")
    text = str(info.value)
    for expected in ("AUTH_MODE=cognito", "durable CHECKPOINTER", "durable RUN_STORE", "BEDROCK_GUARDRAIL_ID"):
        assert expected in text


def test_production_needs_a_pinned_guardrail_version():
    prod = dict(
        app_env="prod",
        auth_mode="cognito",
        cognito_user_pool_id="p",
        cognito_client_id="c",
        checkpointer="agentcore",
        agentcore_memory_id="m",
        run_store="dynamodb",
        runs_table="t",
        bedrock_guardrail_id="gr-1",
        tools_backend="gateway",
        gateway_url="https://gw.example.com/mcp",
    )
    with pytest.raises(ValueError, match="not DRAFT"):
        Settings(_env_file=None, **prod)
    assert Settings(_env_file=None, **prod, bedrock_guardrail_version="3").bedrock_guardrail_version == "3"


def test_secrets_do_not_appear_in_the_repr():
    settings = Settings(_env_file=None, tavily_api_key="tvly-supersecretvalue123", db_password="p@ss:w/rd")
    assert "supersecret" not in repr(settings)
    assert "p@ss" not in repr(settings)


def test_postgres_conninfo_handles_special_characters():
    settings = Settings(
        _env_file=None, db_host="db.local", db_user="tm", db_password="p@ss w/rd:'x", db_name="tripmate"
    )
    conninfo = settings.postgres_conninfo()
    assert "host=db.local" in conninfo and "sslmode=require" in conninfo
    from psycopg.conninfo import conninfo_to_dict

    assert conninfo_to_dict(conninfo)["password"] == "p@ss w/rd:'x"


# ---------- logs ----------


def test_json_logs_carry_the_run_id_and_a_hashed_owner():
    formatter = JsonFormatter()
    record = logging.LogRecord("tripmate.test", logging.INFO, __file__, 1, "run_step_finished", (), None)
    record.status = "completed"
    with bind_run("run-abc", "user-123"):
        line = json.loads(formatter.format(record))
    assert line["msg"] == "run_step_finished" and line["run_id"] == "run-abc" and line["status"] == "completed"
    assert line["owner"] == owner_hash("user-123") and "user-123" not in json.dumps(line)


def test_the_run_id_reaches_child_tasks():
    seen = []

    async def child():
        from tripmate.logs import run_id_var

        seen.append(run_id_var.get())

    async def scenario():
        with bind_run("run-xyz"):
            await asyncio.gather(child(), child())

    asyncio.run(scenario())
    assert seen == ["run-xyz", "run-xyz"]


# ---------- secrets never reach a log line ----------


@pytest.mark.parametrize(
    "text, secret",
    [
        (
            "401 Client Error for url: https://api.openweathermap.org/data/2.5/weather?q=Rome&appid=abc123def456",
            "abc123def456",
        ),
        ("GET https://api.aviationstack.com/v1/airports?access_key=zzz999&limit=10", "zzz999"),
        ("headers: {'Authorization': 'Bearer eyJhbGciOi.payload.sig'}", "eyJhbGciOi.payload.sig"),
        ("x-api-key: s3cr3tvalue", "s3cr3tvalue"),
        ("key AKIAIOSFODNN7EXAMPLE leaked", "AKIAIOSFODNN7EXAMPLE"),
        ("tavily said tvly-abcdefghij123", "tvly-abcdefghij123"),
    ],
)
def test_redact_removes_credentials(text, secret):
    from tripmate.logs import redact

    assert secret not in redact(text)


def test_json_logs_redact_messages_and_extras():
    formatter = JsonFormatter()
    record = logging.LogRecord("t", logging.WARNING, __file__, 1, "failed: %s", ("appid=SECRET1",), None)
    record.error = "url ...?access_key=SECRET2"
    line = formatter.format(record)
    assert "SECRET1" not in line and "SECRET2" not in line


def test_weather_server_errors_never_echo_the_request_url(monkeypatch):
    import requests

    from tripmate.mcp_servers import weather

    class Failed:
        status_code = 401

        def raise_for_status(self):
            raise requests.HTTPError(
                "401 Client Error: Unauthorized for url: https://api.openweathermap.org/x?appid=SUPERSECRET",
                response=self,
            )

    monkeypatch.setattr(weather.requests, "get", lambda *a, **k: Failed())
    with pytest.raises(RuntimeError) as info:
        weather._request_json("https://api.openweathermap.org/x", {"appid": "SUPERSECRET"})
    assert "SUPERSECRET" not in str(info.value) and "HTTP 401" in str(info.value)
    assert info.value.__cause__ is None


def test_tripmate_region_wins_over_the_platform_variables(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.setenv("TRIPMATE_AWS_REGION", "us-east-1")
    assert Settings(_env_file=None).aws_region == "us-east-1"


def test_redact_removes_gateway_keys_and_their_masked_tails():
    """LiteLLM keys are sk-...; its error text even carries a masked tail like (sk-...z7OA)."""
    from tripmate.logs import redact

    full = redact("calling with sk-0123456789abcdefghij0123456789abcdefgh failed")
    masked = redact("Budget has been exceeded! Key=tripmate-worker (sk-...z7OA) Current cost: 5.01")
    assert "0123456789abcdef" not in full
    assert "z7OA" not in masked
