"""Tool layer: long-lived MCP sessions, timeouts and retries, citations, SigV4."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from tripmate import tools
from tripmate.settings import Settings
from tripmate.tools import (
    GATEWAY_TOOLS,
    GatewayTools,
    LocalMcpTools,
    McpSessionPool,
    SigV4HttpxAuth,
    ToolUnavailable,
    extract_sources,
    result_payload,
    safe_url,
)


def text_result(text, is_error=False):
    return SimpleNamespace(content=[SimpleNamespace(text=text)], structuredContent=None, isError=is_error)


class FakeSession:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return await self.behaviour(name, arguments)


class FakeClient:
    """Counts how many sessions were opened, like MultiServerMCPClient.session()."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.opened = 0
        self.sessions = []

    @asynccontextmanager
    async def session(self, name):
        self.opened += 1
        session = FakeSession(self.behaviour)
        self.sessions.append(session)
        yield session


async def ok(name, arguments):
    return text_result('{"ok": true}')


def test_one_session_is_reused_for_many_calls():
    async def scenario():
        client = FakeClient(ok)
        pool = McpSessionPool(client, ["weather"], call_timeout_s=1)
        await pool.start()
        results = await asyncio.gather(*(pool.call("weather", "get_forecast", {"city": "Tokyo"}) for _ in range(5)))
        await pool.close()
        return client, results

    client, results = asyncio.run(scenario())
    assert results == [{"ok": True}] * 5
    assert client.opened == 1  # the old code opened (and for stdio, spawned) one per call


def test_a_hung_call_times_out_reconnects_and_retries_once():
    attempts = {"n": 0}

    async def flaky(name, arguments):
        attempts["n"] += 1
        if attempts["n"] == 1:
            await asyncio.sleep(5)  # longer than the call timeout
        return text_result('{"ok": "second try"}')

    async def scenario():
        client = FakeClient(flaky)
        pool = McpSessionPool(client, ["weather"], call_timeout_s=0.2)
        result = await pool.call("weather", "get_forecast", {})
        await pool.close()
        return client, result

    client, result = asyncio.run(scenario())
    assert result == {"ok": "second try"}
    assert client.opened == 2  # the broken session was replaced before the retry


def test_two_failures_raise_tool_unavailable():
    async def broken(name, arguments):
        raise ConnectionError("down")

    async def scenario():
        pool = McpSessionPool(FakeClient(broken), ["weather"], call_timeout_s=0.2)
        try:
            await pool.call("weather", "get_forecast", {})
        finally:
            await pool.close()

    with pytest.raises(ToolUnavailable):
        asyncio.run(scenario())


def test_an_api_error_is_not_retried():
    async def api_error(name, arguments):
        return text_result("invalid API key", is_error=True)

    async def scenario():
        client = FakeClient(api_error)
        pool = McpSessionPool(client, ["weather"], call_timeout_s=1)
        try:
            await pool.call("weather", "get_forecast", {})
        finally:
            await pool.close()
        return client

    with pytest.raises(ToolUnavailable, match="invalid API key"):
        asyncio.run(scenario())


def test_close_does_not_hang_while_reconnecting():
    class NeverConnects:
        @asynccontextmanager
        async def session(self, name):
            raise ConnectionError("no server")
            yield  # pragma: no cover

    async def scenario():
        pool = McpSessionPool(NeverConnects(), ["weather"], call_timeout_s=1, connect_timeout_s=0.2)
        await pool.start()
        await asyncio.sleep(0.05)
        with pytest.raises(ToolUnavailable):
            await pool.call("weather", "x", {})
        started = asyncio.get_running_loop().time()
        await pool.close()
        return asyncio.get_running_loop().time() - started

    assert asyncio.run(scenario()) < 6


def test_unconfigured_servers_fail_fast_without_spawning_anything():
    settings = Settings(_env_file=None)  # no API keys
    backend = LocalMcpTools(settings, client=FakeClient(ok))

    async def scenario():
        with pytest.raises(ToolUnavailable, match="TAVILY_API_KEY"):
            await backend.search_hotels("hotels in Tokyo")
        return await backend.health()

    health = asyncio.run(scenario())
    assert health["tavily"].startswith("off")


def test_gateway_backend_uses_target_prefixed_tool_names():
    client = FakeClient(ok)
    settings = Settings(_env_file=None, tools_backend="gateway", gateway_url="https://gw.example.com/mcp")
    backend = GatewayTools(settings, client=client)

    async def scenario():
        await backend.forecast("Tokyo")
        await backend.search_hotels("hotels in Tokyo")
        await backend.close()

    asyncio.run(scenario())
    calls = client.sessions[0].calls
    assert calls[0] == (GATEWAY_TOOLS["forecast"], {"q": "Tokyo", "units": "metric", "cnt": 16})
    assert calls[1][0] == "tavily___tavily_search"
    assert all("___" in name for name in GATEWAY_TOOLS.values())


def test_result_payload_prefers_structured_content_then_json_then_text():
    assert result_payload(SimpleNamespace(content=[], structuredContent={"a": 1}, isError=False)) == {"a": 1}
    assert result_payload(text_result('{"b": 2}')) == {"b": 2}
    assert result_payload(text_result("plain words")) == "plain words"


def test_sources_from_tavily_json():
    raw = {
        "results": [
            {"title": "Hotel A", "url": "https://a.example/x", "content": "Nice"},
            {"title": "Evil", "url": "javascript:alert(1)", "content": "x"},
            {"title": "Dup", "url": "https://a.example/x", "content": "again"},
            {"title": "Hotel B", "url": "http://b.example/", "content": "Ok"},
        ]
    }
    sources = extract_sources(raw)
    assert [s.url for s in sources] == ["https://a.example/x", "http://b.example/"]
    assert sources[0].title == "Hotel A"


def test_sources_from_the_tavily_mcp_text_format():
    raw = (
        "Detailed Results:\n\nTitle: Park Hotel\nURL: https://park.example/\nContent: Central.\n\n"
        "Title: River Inn\nURL: https://river.example/inn\nContent: Quiet."
    )
    sources = extract_sources(raw)
    assert [(s.title, s.url) for s in sources] == [
        ("Park Hotel", "https://park.example/"),
        ("River Inn", "https://river.example/inn"),
    ]


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", "data:text/html,x", "file:///etc/passwd", "https://", 5, "x" * 600]
)
def test_unsafe_urls_are_dropped(url):
    assert safe_url(url) is None


def test_sigv4_auth_signs_the_request():
    credentials = SimpleNamespace(
        get_frozen_credentials=lambda: SimpleNamespace(access_key="AKIDEXAMPLE", secret_key="secret", token=None)
    )
    session = SimpleNamespace(get_credentials=lambda: credentials)
    auth = SigV4HttpxAuth(region="us-east-1", session=session)
    request = httpx.Request("POST", "https://gw.example.com/mcp", json={"jsonrpc": "2.0", "method": "tools/list"})
    signed = next(auth.auth_flow(request))
    assert signed.headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/us-east-1/bedrock-agentcore/aws4_request" in signed.headers["Authorization"]
    assert "x-amz-date" in {k.lower() for k in signed.headers}


def test_make_tools_follows_settings():
    assert isinstance(tools.make_tools(Settings(_env_file=None, tools_backend="local")), LocalMcpTools)
    gateway = Settings(_env_file=None, tools_backend="gateway", gateway_url="https://gw.example.com/mcp")
    assert isinstance(tools.make_tools(gateway), GatewayTools)
