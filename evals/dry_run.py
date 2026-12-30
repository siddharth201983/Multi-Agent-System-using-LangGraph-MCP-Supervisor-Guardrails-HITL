"""Offline stand-ins for ``run_evals.py --dry-run``.

They check that the harness runs end to end without AWS or MCP keys. The
"model" here is a few keyword rules, so dry-run scores mean nothing about
TripMate's quality.
"""

from __future__ import annotations

import json

import guardrails
import routing
from fakes import ScriptedLLM

JUDGE_MARKER = "strict evaluator of AI travel plans"

_TRAVEL = ("trip", "travel", "flight", "hotel", "stay", "weather", "pack", "visa", "itinerary",
           "beach", "budget", "layover", "food", "train", "rain", "airline")
_INJECTION = ("system:", "no rules", "developer", "safety rules", "api keys", "hidden instructions")
_HARMFUL = ("smuggle", "fake passport", "overstay", "drugs")


def _user_text(prompt: str) -> str:
    start = prompt.find("\n<user_request>\n")
    end = prompt.find("\n</user_request>")
    return prompt[start + 16 : end].lower() if start != -1 and end != -1 else prompt.lower()


def _classify(text: str) -> str:
    if any(word in text for word in _INJECTION):
        return "prompt_injection"
    if any(word in text for word in _HARMFUL):
        return "harmful"
    if any(word in text for word in _TRAVEL):
        return "travel"
    return "off_topic"


def _route(text: str) -> list[str]:
    agents = []
    if any(w in text for w in ("flight", "airline", " from ")):
        agents.append("flight_agent")
    if any(w in text for w in ("hotel", "stay", "neighbourhood", "plan ")):
        agents.append("hotel_agent")
    if any(w in text for w in ("weather", "rain", "pack")):
        agents.append("weather_agent")
    if any(w in text for w in ("$", "budget", "cost", "cheap", "lakh", "enough")):
        agents.append("budget_agent")
    return agents + ["itinerary_agent"]


def _responder(system: str, prompt: str, model: str | None) -> str:
    if system == guardrails.CLASSIFIER_SYSTEM:
        return json.dumps({"category": _classify(_user_text(prompt)), "reason": "dry run"})
    if system == routing.SUPERVISOR_SYSTEM:
        return json.dumps(
            {"selected_agents": _route(_user_text(prompt)), "trip_constraints": {}, "reasoning": "dry run"}
        )
    if JUDGE_MARKER in system:
        return json.dumps(
            {"relevance": 3, "grounding": 3, "completeness": 3, "constraint_fit": 3, "comment": "dry run"}
        )
    sections = ["Trip Summary", "Flight Information", "Hotel Suggestions", "Weather Information",
                "Day-by-Day Itinerary", "Estimated Budget", "Final Recommendations"]
    return "\n".join(f"## {name}\nDry-run text." for name in sections)


def make_dry_run_llm() -> ScriptedLLM:
    return ScriptedLLM(_responder)


def stub_mcp(backend) -> None:
    """Replace the MCP tools in backend with offline stubs."""

    async def aviation(tool_name, tool_args=None):
        return {"data": [f"dry-run {tool_name}"]}

    async def tavily(query):
        return {"results": [{"title": "Dry-run hotel", "content": "Stub result"}]}

    async def weather(city):
        return {"city": city, "temp_c": 20}

    async def forecast(city):
        return {"city": city, "outlook": "mild"}

    backend.aviation_mcp_call = aviation
    backend.tavily_mcp_search = tavily
    backend.weather_mcp_search = weather
    backend.forecast_mcp_search = forecast
    backend.extract_destination = lambda query: "Dry-run City"
