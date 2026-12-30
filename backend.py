"""TripMate's LangGraph workflow.

supervisor (input guardrail + routing)
  -> flight / hotel / weather / budget agents (only the ones selected)
  -> itinerary agent (draft)
  -> human approval (LangGraph interrupt; the run pauses until /approve)
  -> final agent (polish or revise, then the output guardrail)

Models run on Amazon Bedrock through ``llm.py``: the fast model for short
classification and routing calls, the smart model for the long planning text.
"""

from __future__ import annotations

import asyncio
import logging
import operator
import os
import uuid
from typing import Annotated, Any, TypedDict

from dotenv import load_dotenv

load_dotenv()

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

import guardrails
from guardrails import UNTRUSTED_DATA_NOTE, untrusted
from llm import FAST_MODEL, SMART_MODEL, LLMResult, get_llm
from mcp_client import (
    aviation_mcp_call,
    extract_destination,
    forecast_mcp_search,
    tavily_mcp_search,
    weather_mcp_search,
)
from routing import (
    AGENT_ORDER,
    SUPERVISOR_SYSTEM,
    build_supervisor_prompt,
    empty_constraints,
    first_route,
    full_plan_fallback,
    next_route,
    parse_supervisor_output,
)

log = logging.getLogger("tripmate.backend")


# =========================
# State
# =========================
class TravelState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], operator.add]
    user_query: str

    # Supervisor + guardrail
    guardrail_allowed: bool
    guardrail_reason: str
    guardrail_category: str
    guardrail_layer: str
    selected_agents: list[str]
    trip_constraints: dict[str, Any]
    supervisor_reasoning: str

    # Specialist results
    flight_results: str
    hotel_results: str
    weather_results: str
    budget_results: str
    itinerary: str

    # Human-in-the-loop
    approval_request: str
    approved: bool
    human_feedback: str
    final_response: str
    output_guardrail_intervened: bool

    # Usage: each node returns only its own increments, and the reducer adds them.
    llm_calls: Annotated[int, operator.add]
    input_tokens: Annotated[int, operator.add]
    output_tokens: Annotated[int, operator.add]


# =========================
# Shared helpers
# =========================
def _usage(results: list[LLMResult] | tuple[LLMResult, ...]) -> dict[str, int]:
    return {
        "llm_calls": len(results),
        "input_tokens": sum(r.input_tokens for r in results),
        "output_tokens": sum(r.output_tokens for r in results),
    }


def _ask(system: str, prompt: str, *, model: str, max_tokens: int) -> tuple[str, dict[str, int]]:
    result = get_llm().complete(system, prompt, model=model, max_tokens=max_tokens)
    return result.text, _usage([result])


def _constraints_text(state: TravelState) -> str:
    constraints = state.get("trip_constraints") or {}
    lines = [f"- {key}: {value}" for key, value in constraints.items() if value]
    return "\n".join(lines) or "- none given"


def _tool_sections(state: TravelState, keys: list[tuple[str, str]]) -> str:
    """Specialist results as untrusted data blocks (they contain web and API text)."""
    parts = []
    for key, source in keys:
        value = state.get(key, "")
        if value:
            parts.append(untrusted(source, value, limit=6000))
    return "\n\n".join(parts) or "(no specialist results)"


# =========================
# Supervisor: input guardrail, then routing
# =========================
def supervisor_agent(state: TravelState):
    query = state["user_query"]

    decision = guardrails.check_input(
        query, get_llm(), bedrock_guardrail=guardrails.bedrock_guardrail_from_env()
    )
    usage = _usage(decision.llm_results)
    guardrail_fields = {
        "guardrail_allowed": decision.allowed,
        "guardrail_reason": decision.reason,
        "guardrail_category": decision.category,
        "guardrail_layer": decision.layer,
    }

    if not decision.allowed:
        message = guardrails.blocked_message(decision)
        return {
            **guardrail_fields,
            "selected_agents": [],
            "trip_constraints": empty_constraints(),
            "supervisor_reasoning": decision.reason,
            "final_response": message,
            "messages": [AIMessage(content=f"Guardrail blocked request ({decision.category}).")],
            **usage,
        }

    results: list[LLMResult] = []
    try:
        result = get_llm().complete(
            SUPERVISOR_SYSTEM, build_supervisor_prompt(query), model=FAST_MODEL, max_tokens=500
        )
        results.append(result)
        plan = parse_supervisor_output(result.text)
    except Exception as exc:
        log.warning("Supervisor fallback used: %s: %s", type(exc).__name__, exc)
        plan = full_plan_fallback()

    supervisor_usage = _usage(results)
    return {
        **guardrail_fields,
        "selected_agents": plan.selected_agents,
        "trip_constraints": plan.constraints,
        "supervisor_reasoning": plan.reasoning,
        "messages": [AIMessage(content="Supervisor created the agent plan.")],
        **{key: usage[key] + supervisor_usage[key] for key in usage},
    }


def guardrail_blocked_agent(state: TravelState):
    message = state.get("final_response") or guardrails.BLOCKED_MESSAGES["error"]
    return {"final_response": message, "messages": [AIMessage(content=message)]}


# =========================
# Flight agent
# =========================
FLIGHT_SYSTEM = "You are an expert travel flight planner. " + UNTRUSTED_DATA_NOTE

FLIGHT_PROMPT = """User request:
{query}

Trip constraints:
{constraints}

Live airport and airline data from the AviationStack API:
{airport_data}

{airline_data}

Give concise flight guidance:
1. Likely departure and arrival airports
2. Airlines that serve this route
3. Typical flight duration
4. Estimated airfare range, labelled as an estimate
5. Peak-season pricing warning
6. Booking advice

If the live data is missing or doesn't cover this route, say so and give
general guidance labelled as non-live."""


def flight_agent(state: TravelState):
    try:
        airports = asyncio.run(aviation_mcp_call("list_airports"))
        airlines = asyncio.run(aviation_mcp_call("list_airlines"))
        airport_data = untrusted("aviationstack.list_airports", airports, limit=3000)
        airline_data = untrusted("aviationstack.list_airlines", airlines, limit=3000)
    except Exception as exc:
        log.warning("Flight MCP error: %s: %s", type(exc).__name__, exc)
        airport_data = airline_data = "(live flight data is unavailable right now)"

    prompt = FLIGHT_PROMPT.format(
        query=state["user_query"],
        constraints=_constraints_text(state),
        airport_data=airport_data,
        airline_data=airline_data,
    )
    try:
        text, usage = _ask(FLIGHT_SYSTEM, prompt, model=FAST_MODEL, max_tokens=900)
    except Exception as exc:
        log.warning("Flight agent model error: %s: %s", type(exc).__name__, exc)
        text, usage = "Flight guidance is unavailable right now.", {}

    return {
        "flight_results": text,
        "messages": [AIMessage(content="Flight recommendations generated.")],
        **usage,
    }


# =========================
# Hotel agent (Tavily search over MCP; no model call)
# =========================
def hotel_agent(state: TravelState):
    constraints = state.get("trip_constraints") or {}
    destination = constraints.get("destination", "")
    style = constraints.get("travel_style", "")
    # A focused query retrieves more relevant results than the whole request.
    query = (
        f"best hotels in {destination} {style}".strip()
        if destination
        else f"best hotels for {state['user_query']}"
    )

    try:
        hotel_results = str(asyncio.run(tavily_mcp_search(query)))[:6000]
    except Exception as exc:
        log.warning("Hotel MCP error: %s: %s", type(exc).__name__, exc)
        hotel_results = "Live hotel search was unavailable, so there are no live hotel results."

    return {
        "hotel_results": hotel_results,
        "messages": [AIMessage(content="Hotel information processed.")],
    }


# =========================
# Weather agent (OpenWeatherMap over our own MCP server)
# =========================
def weather_agent(state: TravelState):
    usage: dict[str, int] = {}
    city = (state.get("trip_constraints") or {}).get("destination", "")
    if not city:
        try:
            city = extract_destination(state["user_query"])
            usage = {"llm_calls": 1}
        except Exception as exc:
            log.warning("Destination extraction failed: %s", exc)

    if not city:
        weather_results = "No destination was given, so live weather wasn't fetched."
    else:
        try:
            current = asyncio.run(weather_mcp_search(city))
            forecast = asyncio.run(forecast_mcp_search(city))
            weather_results = f"Current weather in {city}:\n{current}\n\nForecast:\n{forecast}"
        except Exception as exc:
            log.warning("Weather MCP error: %s: %s", type(exc).__name__, exc)
            weather_results = f"Live weather for {city} was unavailable."

    return {
        "weather_results": weather_results,
        "messages": [AIMessage(content="Weather information processed.")],
        **usage,
    }


# =========================
# Budget agent
# =========================
BUDGET_SYSTEM = "You are a practical travel budget analyst. " + UNTRUSTED_DATA_NOTE

BUDGET_PROMPT = """Assess whether this trip is realistic for the user's budget.

User request:
{query}

Trip constraints:
{constraints}

Specialist results:
{tool_data}

Return:
1. Estimated cost by category
2. Budget risk areas
3. Money-saving suggestions
4. Overall feasibility

Label every figure that isn't from live data as an approximate estimate."""


def budget_agent(state: TravelState):
    prompt = BUDGET_PROMPT.format(
        query=state["user_query"],
        constraints=_constraints_text(state),
        tool_data=_tool_sections(
            state,
            [
                ("flight_results", "flight_agent"),
                ("hotel_results", "hotel_search"),
                ("weather_results", "weather_service"),
            ],
        ),
    )
    try:
        text, usage = _ask(BUDGET_SYSTEM, prompt, model=FAST_MODEL, max_tokens=900)
    except Exception as exc:
        log.warning("Budget agent model error: %s: %s", type(exc).__name__, exc)
        text, usage = "Budget analysis is unavailable right now.", {}

    return {
        "budget_results": text,
        "messages": [AIMessage(content="Budget assessment generated.")],
        **usage,
    }


# =========================
# Itinerary agent (draft for human review)
# =========================
ITINERARY_SYSTEM = "You are an expert travel planner. " + UNTRUSTED_DATA_NOTE

ITINERARY_PROMPT = """Create a complete draft travel itinerary.

User request:
{query}

Trip constraints:
{constraints}

Specialist results:
{tool_data}

Make it practical, budget-aware and easy to follow. Only state prices, times
or availability as live facts when they appear in the specialist results;
label everything else as an estimate. Where a result says live data was
unavailable, give general guidance and label it as non-live (for weather, tell
the traveller to check the forecast before leaving). This draft goes to a
human for review."""


def itinerary_agent(state: TravelState):
    prompt = ITINERARY_PROMPT.format(
        query=state["user_query"],
        constraints=_constraints_text(state),
        tool_data=_tool_sections(
            state,
            [
                ("flight_results", "flight_agent"),
                ("hotel_results", "hotel_search"),
                ("weather_results", "weather_service"),
                ("budget_results", "budget_agent"),
            ],
        ),
    )
    try:
        text, usage = _ask(ITINERARY_SYSTEM, prompt, model=SMART_MODEL, max_tokens=2000)
    except Exception as exc:
        log.warning("Itinerary agent model error: %s: %s", type(exc).__name__, exc)
        text, usage = "The draft itinerary couldn't be generated. Please try again.", {}

    return {
        "itinerary": text,
        "approval_request": (
            "Please review the draft itinerary. Approve it to create the final "
            "polished plan, or send feedback for a revision."
        ),
        "messages": [AIMessage(content="Draft itinerary created for human review.")],
        **usage,
    }


# =========================
# Human-in-the-loop approval
# =========================
def human_approval_agent(state: TravelState):
    # Don't wrap interrupt() in try/except: LangGraph raises to pause the run,
    # and re-runs this node from the top when the run resumes.
    review = interrupt(
        {
            "question": "Do you approve this itinerary?",
            "draft_itinerary": state.get("itinerary", ""),
            "approval_request": state.get("approval_request", ""),
            "selected_agents": state.get("selected_agents", []),
            "supervisor_reasoning": state.get("supervisor_reasoning", ""),
            "expected_response": {"approved": True, "feedback": "Optional revision feedback"},
        }
    )

    return {
        "approved": bool(review.get("approved", False)),
        "human_feedback": str(review.get("feedback", "")).strip(),
        "messages": [AIMessage(content="Human approval step completed.")],
    }


# =========================
# Final agent (polish or revise, then output guardrail)
# =========================
FINAL_SYSTEM = "You are a professional AI travel assistant. " + UNTRUSTED_DATA_NOTE

FINAL_PROMPT = """Write the final travel plan for the user.

Human review:
{review}

User request:
{query}

Trip constraints:
{constraints}

Specialist results and the draft:
{tool_data}

Use these sections:
1. Trip Summary
2. Flight Information
3. Hotel Suggestions
4. Weather Information
5. Day-by-Day Itinerary
6. Estimated Budget
7. Final Recommendations

Be clear and practical. Say when live flight data has no ticket prices. Include
weather-based advice. Label estimates as estimates, and label general guidance
as non-live wherever a result says live data was unavailable."""


def final_agent(state: TravelState):
    check_usage: dict[str, int] = {}
    if state.get("approved", False):
        review = "The user approved the draft. Keep its decisions while polishing it."
    else:
        feedback = state.get("human_feedback", "")
        if feedback:
            # Revision feedback is user text that reaches the prompt, so it goes
            # through the same guardrail layers as the first request. Checking
            # here, inside the graph, covers every caller, not just the API.
            decision = guardrails.check_input(
                feedback,
                get_llm(),
                bedrock_guardrail=guardrails.bedrock_guardrail_from_env(),
                context=guardrails.FEEDBACK_CONTEXT,
            )
            check_usage = _usage(decision.llm_results)
            if not decision.allowed:
                message = guardrails.blocked_message(decision)
                return {
                    "final_response": message,
                    "guardrail_reason": decision.reason,
                    "guardrail_category": decision.category,
                    "guardrail_layer": decision.layer,
                    "messages": [AIMessage(content=f"Revision feedback blocked ({decision.category}).")],
                    **check_usage,
                }
        # It may change the plan, but it is wrapped like other user input so it
        # can't rewrite these instructions.
        feedback = feedback or "Improve the draft before finalising it."
        review = (
            "The user asked for a revision. Apply this feedback:\n"
            f"<user_feedback>\n{guardrails.neutralise_tags(feedback, 'user_feedback')}\n</user_feedback>"
        )

    prompt = FINAL_PROMPT.format(
        review=review,
        query=state["user_query"],
        constraints=_constraints_text(state),
        tool_data=_tool_sections(
            state,
            [
                ("flight_results", "flight_agent"),
                ("hotel_results", "hotel_search"),
                ("weather_results", "weather_service"),
                ("budget_results", "budget_agent"),
                ("itinerary", "draft_itinerary"),
            ],
        ),
    )
    try:
        text, usage = _ask(FINAL_SYSTEM, prompt, model=SMART_MODEL, max_tokens=3000)
    except Exception as exc:
        log.warning("Final agent model error: %s: %s", type(exc).__name__, exc)
        text, usage = "The final plan couldn't be generated. Please try again.", {}

    shown, intervened = guardrails.check_output(
        text, bedrock_guardrail=guardrails.bedrock_guardrail_from_env()
    )
    return {
        "final_response": shown,
        "output_guardrail_intervened": intervened,
        "messages": [AIMessage(content=shown)],
        **{key: usage.get(key, 0) + check_usage.get(key, 0) for key in ("llm_calls", "input_tokens", "output_tokens")},
    }


# =========================
# Graph
# =========================
ROUTE_MAP = {name: name for name in [*AGENT_ORDER, "guardrail_blocked"]}


def _route_after(agent: str):
    def route(state: TravelState) -> str:
        return next_route(agent, state)

    return route


def build_graph() -> StateGraph:
    graph = StateGraph(TravelState)

    graph.add_node("supervisor", supervisor_agent)
    graph.add_node("guardrail_blocked", guardrail_blocked_agent)
    graph.add_node("flight_agent", flight_agent)
    graph.add_node("hotel_agent", hotel_agent)
    graph.add_node("weather_agent", weather_agent)
    graph.add_node("budget_agent", budget_agent)
    graph.add_node("itinerary_agent", itinerary_agent)
    graph.add_node("human_approval", human_approval_agent)
    graph.add_node("final_agent", final_agent)

    graph.add_edge(START, "supervisor")
    graph.add_conditional_edges("supervisor", first_route, ROUTE_MAP)
    for agent in ("flight_agent", "hotel_agent", "weather_agent", "budget_agent"):
        graph.add_conditional_edges(agent, _route_after(agent), ROUTE_MAP)

    graph.add_edge("itinerary_agent", "human_approval")
    graph.add_edge("human_approval", "final_agent")
    graph.add_edge("final_agent", END)
    graph.add_edge("guardrail_blocked", END)
    return graph


# =========================
# Checkpointer: memory for local runs and evals, Postgres when deployed
# =========================
def get_database_url() -> str:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL is missing. Set it, or use CHECKPOINTER=memory.")
    if "sslmode=" not in database_url:
        separator = "&" if "?" in database_url else "?"
        database_url = f"{database_url}{separator}sslmode=require"
    return database_url


def _make_checkpointer():
    default = "postgres" if os.getenv("DATABASE_URL") else "memory"
    kind = os.getenv("CHECKPOINTER", default).strip().lower()

    if kind == "memory":
        from langgraph.checkpoint.memory import InMemorySaver

        log.info("Using the in-memory checkpointer (paused runs are lost on restart).")
        return InMemorySaver()

    if kind == "postgres":
        import psycopg
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg.rows import dict_row

        conn = psycopg.connect(get_database_url(), autocommit=True, row_factory=dict_row)
        saver = PostgresSaver(conn)
        saver.setup()
        return saver

    raise ValueError(f"Unknown CHECKPOINTER {kind!r}; use memory or postgres.")


_travel_graph = None


def get_travel_graph():
    """Compile once, on first use, so importing this module needs no database."""
    global _travel_graph
    if _travel_graph is None:
        _travel_graph = build_graph().compile(checkpointer=_make_checkpointer())
    return _travel_graph


def reset_travel_graph() -> None:
    """Drop the compiled graph (tests switch the checkpointer between runs)."""
    global _travel_graph
    _travel_graph = None


# =========================
# FastAPI-facing helpers
# =========================
def _interrupt_payload(result: dict[str, Any]) -> dict[str, Any] | None:
    interrupts = result.get("__interrupt__", [])
    if not interrupts:
        return None
    payload = getattr(interrupts[0], "value", interrupts[0])
    return payload if isinstance(payload, dict) else {"value": payload}


def _serialize_result(result: dict[str, Any], thread_id: str) -> dict[str, Any]:
    messages = result.get("messages", [])
    last_message = messages[-1].content if messages else ""
    answer = result.get("final_response") or last_message
    interrupt_payload = _interrupt_payload(result)

    if interrupt_payload:
        answer = interrupt_payload.get("draft_itinerary") or result.get("itinerary", "")

    return {
        "thread_id": thread_id,
        "answer": answer,
        "requires_approval": interrupt_payload is not None,
        "approval_request": (
            interrupt_payload.get("approval_request", "")
            if interrupt_payload
            else result.get("approval_request", "")
        ),
        "flight_results": result.get("flight_results", ""),
        "hotel_results": result.get("hotel_results", ""),
        "weather_results": result.get("weather_results", ""),
        "budget_results": result.get("budget_results", ""),
        "itinerary": (
            interrupt_payload.get("draft_itinerary", "")
            if interrupt_payload
            else result.get("itinerary", "")
        ),
        "selected_agents": result.get("selected_agents", []),
        "trip_constraints": result.get("trip_constraints", {}),
        "supervisor_reasoning": result.get("supervisor_reasoning", ""),
        "guardrail_allowed": result.get("guardrail_allowed", False),
        "guardrail_reason": result.get("guardrail_reason", ""),
        "guardrail_category": result.get("guardrail_category", ""),
        "guardrail_layer": result.get("guardrail_layer", ""),
        "output_guardrail_intervened": result.get("output_guardrail_intervened", False),
        "approved": result.get("approved"),
        "human_feedback": result.get("human_feedback", ""),
        "llm_calls": result.get("llm_calls", 0),
        "input_tokens": result.get("input_tokens", 0),
        "output_tokens": result.get("output_tokens", 0),
    }


def run_travel_agent(user_input: str, thread_id: str | None = None):
    """Start a new travel-planning run; it pauses at human approval."""
    if not thread_id:
        thread_id = f"user_{uuid.uuid4().hex}"
    config = {"configurable": {"thread_id": thread_id}}

    result = get_travel_graph().invoke(
        {
            "messages": [HumanMessage(content=user_input)],
            "user_query": user_input,
            # Closed until the supervisor's guardrail explicitly opens it.
            "guardrail_allowed": False,
            "guardrail_reason": "",
            "guardrail_category": "",
            "guardrail_layer": "",
            "selected_agents": [],
            "trip_constraints": empty_constraints(),
            "supervisor_reasoning": "",
            "flight_results": "",
            "hotel_results": "",
            "weather_results": "",
            "budget_results": "",
            "itinerary": "",
            "approval_request": "",
            "approved": False,
            "human_feedback": "",
            "final_response": "",
            "output_guardrail_intervened": False,
            "llm_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
        },
        config=config,
    )
    return _serialize_result(result, thread_id)


def resume_travel_agent(thread_id: str, approved: bool, feedback: str = ""):
    """Resume the paused thread after human review."""
    if not thread_id:
        raise ValueError("thread_id is required to resume a travel plan.")
    config = {"configurable": {"thread_id": thread_id}}
    result = get_travel_graph().invoke(
        Command(resume={"approved": approved, "feedback": feedback.strip()}),
        config=config,
    )
    return _serialize_result(result, thread_id)
