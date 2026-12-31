"""Where TripMate's live data comes from: MCP tool backends.

Two backends share one interface (``ToolBackend``), so the graph doesn't care
where it runs:

* ``LocalMcpTools`` (local runs and Plan A, ECS): Tavily as a remote MCP
  server, AviationStack and our weather server as stdio MCP servers inside the
  container. The API keys are environment variables of the container.
* ``GatewayTools`` (Plan B, AgentCore): ONE remote MCP endpoint, AgentCore
  Gateway, signed with the runtime's IAM role (SigV4). Gateway adds the API
  keys from AgentCore Identity on the way out, so they never enter the agent.

The fix for "a new MCP session on every tool call": the original code used
the adapter's default, which opens a session per call, and for a stdio server
that means starting a process each time. ``McpSessionPool`` keeps one
long-lived session per server instead. Each session is owned by its own task
(anyio requires a context to be closed by the task that opened it), and a
broken session is re-opened by that owner task.

Every call has a timeout and one retry. If a tool still fails, the agent says
"live data unavailable" and the run carries on: one slow API never sinks the
whole plan.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

from tripmate.settings import Settings, get_settings

log = logging.getLogger("tripmate.tools")

BASE_DIR = Path(__file__).resolve().parent.parent

# Third-party MCP server, pinned. Unpinned, uvx would download and run whatever
# version is latest on PyPI each time. The Docker image installs this exact
# version at build time; locally, uvx fetches it once and caches it.
AVIATIONSTACK_MCP_VERSION = "1.8.1"

# Variables an MCP subprocess may inherit. Everything else (other API keys, AWS
# credentials) stays out of third-party server processes.
SUBPROCESS_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "UV_CACHE_DIR",
    "UV_NATIVE_TLS",
    "UV_PYTHON",
    # Windows
    "SYSTEMROOT",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PATHEXT",
    "COMSPEC",
)

# Gateway names a tool "<target name>___<tool name>". The target names are set
# in deploy/agentcore (gateway.tf); the tool names are the MCP tool name for
# Tavily and the OpenAPI operationId for the other two.
GATEWAY_TOOLS = {
    "search_hotels": "tavily___tavily_search",
    "airports": "aviationstack___listAirports",
    "airlines": "aviationstack___listAirlines",
    "current_weather": "openweather___getCurrentWeather",
    "forecast": "openweather___getForecast",
}


class ToolUnavailable(RuntimeError):
    """A tool couldn't be reached or returned an error, after its retry."""


class ToolBackend(Protocol):
    async def start(self) -> None: ...
    async def close(self) -> None: ...
    async def search_hotels(self, query: str) -> Any: ...
    async def airports(self, search: str = "") -> Any: ...
    async def airlines(self, search: str = "") -> Any: ...
    async def current_weather(self, city: str) -> Any: ...
    async def forecast(self, city: str) -> Any: ...
    async def health(self) -> dict[str, str]: ...


# =========================================================
# Results and citations
# =========================================================
def result_payload(result: Any) -> Any:
    """Turn an MCP CallToolResult into plain data (dict, list or text)."""
    texts = [getattr(item, "text", "") for item in (getattr(result, "content", None) or [])]
    text = "\n".join(t for t in texts if t).strip()
    if getattr(result, "isError", False):
        from tripmate.logs import redact

        raise ToolUnavailable(f"the tool returned an error: {redact(text)[:300]}")
    structured = getattr(result, "structuredContent", None)
    if structured:
        return structured
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


@dataclass(frozen=True)
class Source:
    title: str
    url: str
    snippet: str = ""


_TEXT_RESULT = re.compile(
    r"Title:\s*(?P<title>.+?)\s*\n\s*URL:\s*(?P<url>\S+)(?:\s*\n\s*Content:\s*(?P<content>.+?))?(?=\n\s*Title:|\Z)",
    re.DOTALL,
)


def safe_url(url: Any) -> str | None:
    """Only plain http(s) links reach the UI: no javascript:, data: or file:."""
    if not isinstance(url, str) or len(url) > 500:
        return None
    parsed = httpx.URL(url) if url.startswith(("http://", "https://")) else None
    if parsed is None or not parsed.host:
        return None
    return str(parsed)


def extract_sources(raw: Any, limit: int = 5) -> list[Source]:
    """Pull (title, url, snippet) out of a web-search result.

    Handles Tavily's JSON (``{"results": [...]}``, which Gateway returns) and
    the Tavily MCP server's text format (``Title: ... URL: ... Content: ...``).
    The URLs come from the search result, never from the model, so a citation
    can't be invented.
    """
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            data = None

    items: list[Mapping[str, Any]] = []
    if isinstance(data, Mapping) and isinstance(data.get("results"), list):
        items = [r for r in data["results"] if isinstance(r, Mapping)]
    elif isinstance(data, list):
        items = [r for r in data if isinstance(r, Mapping)]
    elif isinstance(raw, str):
        items = [m.groupdict() for m in _TEXT_RESULT.finditer(raw)]

    sources: list[Source] = []
    seen: set[str] = set()
    for item in items:
        url = safe_url(str(item.get("url") or "").strip())
        if not url or url in seen:
            continue
        seen.add(url)
        title = " ".join(str(item.get("title") or url).split())[:150]
        snippet = " ".join(str(item.get("content") or "").split())[:400]
        sources.append(Source(title=title, url=url, snippet=snippet))
        if len(sources) >= limit:
            break
    return sources


# =========================================================
# Long-lived MCP sessions
# =========================================================
class McpSessionPool:
    """One long-lived MCP session per server, reconnected when it breaks."""

    def __init__(
        self,
        client: Any,
        servers: list[str],
        *,
        call_timeout_s: float,
        connect_timeout_s: float = 30.0,
    ) -> None:
        self._client = client
        self._servers = list(servers)
        self._call_timeout_s = call_timeout_s
        self._connect_timeout_s = connect_timeout_s
        self._sessions: dict[str, Any] = {}
        self._ready = {name: asyncio.Event() for name in self._servers}
        self._broken = {name: asyncio.Event() for name in self._servers}
        self._owners: dict[str, asyncio.Task[None]] = {}
        self._closing = False

    async def start(self) -> None:
        for name in self._servers:
            if name not in self._owners:
                self._owners[name] = asyncio.create_task(self._own(name), name=f"mcp-{name}")

    async def close(self) -> None:
        self._closing = True
        for event in self._broken.values():
            event.set()
        owners = list(self._owners.values())
        if owners:
            _, pending = await asyncio.wait(owners, timeout=5)
            for task in pending:  # e.g. sleeping before a reconnect
                task.cancel()
            await asyncio.gather(*owners, return_exceptions=True)
        self._owners.clear()

    def status(self) -> dict[str, str]:
        return {name: ("connected" if name in self._sessions else "connecting") for name in self._servers}

    async def _own(self, name: str) -> None:
        """Open the session, hold it until it breaks or we close, then retry."""
        backoff = 1.0
        while not self._closing:
            try:
                async with self._client.session(name) as session:
                    self._broken[name].clear()
                    if self._closing:
                        break
                    self._sessions[name] = session
                    self._ready[name].set()
                    backoff = 1.0
                    log.info("mcp_session_open", extra={"server": name})
                    await self._broken[name].wait()
            except Exception as exc:
                log.warning("mcp_session_failed", extra={"server": name, "error": f"{type(exc).__name__}: {exc}"[:300]})
            finally:
                self._sessions.pop(name, None)
                self._ready[name].clear()
            if not self._closing:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _session(self, name: str) -> Any:
        if name not in self._ready:
            raise ToolUnavailable(f"the {name} tools are not configured")
        if name not in self._owners:
            await self.start()
        try:
            await asyncio.wait_for(self._ready[name].wait(), timeout=self._connect_timeout_s)
        except TimeoutError as exc:
            raise ToolUnavailable(f"the {name} MCP server did not connect in time") from exc
        session = self._sessions.get(name)
        if session is None:
            raise ToolUnavailable(f"the {name} MCP server is reconnecting")
        return session

    async def call(self, server: str, tool: str, arguments: dict[str, Any]) -> Any:
        last_error = "no attempt made"
        for attempt in (1, 2):
            session = await self._session(server)
            try:
                result = await asyncio.wait_for(session.call_tool(tool, arguments), timeout=self._call_timeout_s)
                return result_payload(result)
            except ToolUnavailable:
                raise  # the API answered with an error; retrying won't change it
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"[:300]
                log.warning(
                    "tool_call_failed", extra={"server": server, "tool": tool, "attempt": attempt, "error": last_error}
                )
                # Anything else (timeout, dropped connection, dead process)
                # may be the session itself: re-open it before the retry. Only
                # if it is still the current one: another caller may already
                # have replaced it.
                if self._sessions.get(server) is session:
                    self._broken[server].set()
                if attempt == 1:
                    await asyncio.sleep(0.5)
        raise ToolUnavailable(f"{server}.{tool} failed twice: {last_error}")


def _subprocess_env(**updates: str | None) -> dict[str, str]:
    """Minimal environment for an MCP subprocess: the allowlist plus its own key."""
    import os

    env = {key: value for key, value in os.environ.items() if key in SUBPROCESS_ENV_ALLOWLIST}
    env.update({key: value for key, value in updates.items() if value})
    return env


def _secret(value: Any) -> str | None:
    return value.get_secret_value() if value is not None else None


# =========================================================
# Backend 1: local MCP servers (local runs, Plan A)
# =========================================================
class LocalMcpTools:
    def __init__(self, settings: Settings | None = None, client: Any = None) -> None:
        settings = settings or get_settings()
        self._missing: dict[str, str] = {}
        connections: dict[str, dict[str, Any]] = {}

        tavily_key = _secret(settings.tavily_api_key)
        if tavily_key:
            # The key goes in a header, not the URL: URLs end up in proxy logs.
            connections["tavily"] = {
                "transport": "streamable_http",
                "url": "https://mcp.tavily.com/mcp/",
                "headers": {"Authorization": f"Bearer {tavily_key}"},
            }
        else:
            self._missing["tavily"] = "TAVILY_API_KEY is not set"

        aviation_key = _secret(settings.aviation_stack_api_key)
        aviation_binary = shutil.which("aviationstack-mcp")
        if aviation_key and (aviation_binary or shutil.which("uvx")):
            command, args = (
                (aviation_binary, [])
                if aviation_binary
                else (shutil.which("uvx") or "uvx", [f"aviationstack-mcp=={AVIATIONSTACK_MCP_VERSION}"])
            )
            connections["aviationstack"] = {
                "transport": "stdio",
                "command": command,
                "args": args,
                "env": _subprocess_env(AVIATION_STACK_API_KEY=aviation_key),
            }
        else:
            self._missing["aviationstack"] = (
                "AVIATION_STACK_API_KEY is not set" if not aviation_key else "uvx / aviationstack-mcp not found"
            )

        weather_key = _secret(settings.openweather_api_key)
        if weather_key:
            connections["weather"] = {
                "transport": "stdio",
                "command": sys.executable,
                "args": ["-m", "tripmate.mcp_servers.weather"],
                "cwd": str(BASE_DIR),
                "env": _subprocess_env(OPENWEATHER_API_KEY=weather_key),
            }
        else:
            self._missing["weather"] = "OPENWEATHER_API_KEY is not set"

        if client is None:
            from langchain_mcp_adapters.client import MultiServerMCPClient

            client = MultiServerMCPClient(connections)  # type: ignore[arg-type]
        self._pool = McpSessionPool(client, list(connections), call_timeout_s=settings.tool_timeout_s)

    async def start(self) -> None:
        await self._pool.start()

    async def close(self) -> None:
        await self._pool.close()

    async def _call(self, server: str, tool: str, arguments: dict[str, Any]) -> Any:
        if server in self._missing:
            raise ToolUnavailable(self._missing[server])
        return await self._pool.call(server, tool, arguments)

    async def search_hotels(self, query: str) -> Any:
        return await self._call("tavily", "tavily_search", {"query": query, "max_results": 5})

    async def airports(self, search: str = "") -> Any:
        return await self._call("aviationstack", "list_airports", {})

    async def airlines(self, search: str = "") -> Any:
        return await self._call("aviationstack", "list_airlines", {})

    async def current_weather(self, city: str) -> Any:
        return await self._call("weather", "get_current_weather", {"city": city})

    async def forecast(self, city: str) -> Any:
        return await self._call("weather", "get_forecast", {"city": city})

    async def health(self) -> dict[str, str]:
        return {**self._pool.status(), **{name: f"off ({why})" for name, why in self._missing.items()}}


# =========================================================
# Backend 2: AgentCore Gateway (Plan B)
# =========================================================
class SigV4HttpxAuth(httpx.Auth):
    """Signs each MCP request with the caller's IAM credentials (SigV4).

    The gateway's authorizer type is AWS_IAM, so the runtime's execution role
    (allowed ``bedrock-agentcore:InvokeGateway``) is the only key needed.
    """

    requires_request_body = True
    _UNSIGNED = frozenset({"connection", "user-agent", "accept-encoding", "content-length", "transfer-encoding"})

    def __init__(self, *, region: str, service: str = "bedrock-agentcore", session: Any = None) -> None:
        self.region = region
        self.service = service
        self._session = session

    def _credentials(self) -> Any:
        if self._session is None:
            import botocore.session

            self._session = botocore.session.get_session()
        credentials = self._session.get_credentials()
        if credentials is None:
            raise ToolUnavailable("no AWS credentials to sign the gateway request")
        return credentials.get_frozen_credentials()

    def auth_flow(self, request: httpx.Request) -> Any:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        headers = {k: v for k, v in request.headers.items() if k.lower() not in self._UNSIGNED}
        aws_request = AWSRequest(method=request.method, url=str(request.url), data=request.content, headers=headers)
        SigV4Auth(self._credentials(), self.service, self.region).add_auth(aws_request)
        for key, value in aws_request.headers.items():
            request.headers[key] = value
        yield request


class GatewayTools:
    def __init__(self, settings: Settings | None = None, client: Any = None) -> None:
        settings = settings or get_settings()
        if client is None:
            from langchain_mcp_adapters.client import MultiServerMCPClient

            client = MultiServerMCPClient(
                {
                    "gateway": {
                        "transport": "streamable_http",
                        "url": settings.gateway_url,
                        "auth": SigV4HttpxAuth(region=settings.aws_region),
                    }
                }
            )
        self._pool = McpSessionPool(client, ["gateway"], call_timeout_s=settings.tool_timeout_s)

    async def start(self) -> None:
        await self._pool.start()

    async def close(self) -> None:
        await self._pool.close()

    async def _call(self, name: str, arguments: dict[str, Any]) -> Any:
        return await self._pool.call("gateway", GATEWAY_TOOLS[name], arguments)

    async def search_hotels(self, query: str) -> Any:
        return await self._call("search_hotels", {"query": query, "max_results": 5})

    async def airports(self, search: str = "") -> Any:
        return await self._call("airports", {"limit": 10})

    async def airlines(self, search: str = "") -> Any:
        return await self._call("airlines", {"limit": 10})

    async def current_weather(self, city: str) -> Any:
        return await self._call("current_weather", {"q": city, "units": "metric"})

    async def forecast(self, city: str) -> Any:
        # cnt=16: two days of 3-hour slots, enough for advice and small enough
        # to fit the prompt (the full 5-day forecast is ~40 slots).
        return await self._call("forecast", {"q": city, "units": "metric", "cnt": 16})

    async def health(self) -> dict[str, str]:
        return self._pool.status()


# =========================================================
# The process-wide backend
# =========================================================
_tools: ToolBackend | None = None


def make_tools(settings: Settings | None = None) -> ToolBackend:
    settings = settings or get_settings()
    if settings.tools_backend == "gateway":
        return GatewayTools(settings)
    if settings.tools_backend == "fake":
        from tripmate.testing import FakeTools

        return FakeTools()
    return LocalMcpTools(settings)


def get_tools() -> ToolBackend:
    global _tools
    if _tools is None:
        _tools = make_tools()
    return _tools


def set_tools(tools: ToolBackend | None) -> None:
    """Swap the process-wide tool backend (tests, evals and app startup)."""
    global _tools
    _tools = tools
