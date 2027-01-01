"""A rejected gateway key or a spent budget must fail the run with that reason (final review, issue 1).

Before the fix, the guardrail's classifier retried and then failed closed, so a
rejected key looked like a blocked request; a budget spent mid-run left every
agent writing a stand-in, and the run still "completed".
"""

import asyncio

from langgraph.checkpoint.memory import InMemorySaver

from tripmate import graph, guardrails, llm, routing, tools
from tripmate.execution import GraphRunner, execute_job
from tripmate.llm import LLMAccessDenied, LLMBudgetExhausted, LLMKeyRejected
from tripmate.runs import Job, MemoryRunStore, RunService
from tripmate.testing import FakeTools, ScriptedLLM

TRAVEL = '{"category": "travel", "reason": "trip planning"}'
PLAN = {
    "selected_agents": ["hotel_agent", "weather_agent", "itinerary_agent"],
    "trip_constraints": {"destination": "Tokyo", "duration": "3 days"},
    "reasoning": "needs a hotel and the weather",
}


def _run_job(responder):
    fake = ScriptedLLM(responder)
    llm.set_llm(fake)
    tools.set_tools(FakeTools())

    async def scenario():
        store = MemoryRunStore()
        svc = RunService(store, quota_runs_per_day=10, quota_active_runs=10)
        run = await svc.create("alice", "Plan 3 days in Tokyo")
        job = Job(kind="start", run_id=run.run_id, owner="alice", message="Plan 3 days in Tokyo")
        await execute_job(job, store, GraphRunner(InMemorySaver()))
        return await store.get(run.run_id)

    return asyncio.run(scenario()), fake


def test_access_errors_are_llm_errors_but_not_unavailable():
    assert issubclass(LLMKeyRejected, LLMAccessDenied) and issubclass(LLMBudgetExhausted, LLMAccessDenied)
    assert issubclass(LLMAccessDenied, llm.LLMError)
    assert not issubclass(LLMAccessDenied, llm.LLMUnavailable)


def test_rejected_key_fails_the_run_with_its_reason_and_no_retry():
    def responder(system, prompt, model):
        return LLMKeyRejected("LLM gateway rejected the key (HTTP 401).")

    run, fake = _run_job(responder)

    assert run.status == "failed"
    assert "rejected the key" in run.error
    assert len(fake.calls) == 1  # the guardrail's first call; no retry, no fail-closed "blocked"


def test_budget_spent_mid_run_fails_the_run_instead_of_completing_with_stand_ins():
    def responder(system, prompt, model):
        if system == guardrails.CLASSIFIER_SYSTEM:
            return TRAVEL
        if system == routing.SUPERVISOR_SYSTEM:
            return PLAN
        return LLMBudgetExhausted("LLM budget exhausted for this consumer; the gateway refused the call.")

    run, fake = _run_job(responder)

    assert run.status == "failed"
    assert "budget exhausted" in run.error
    assert not any(c["system"] == graph.FINAL_SYSTEM for c in fake.calls)


def test_access_failure_log_event_matches_the_alarm_filter(caplog):
    """deploy/ecs/monitoring.tf counts this exact JSON msg; the log line and the filter must agree."""
    import json
    import logging
    from pathlib import Path

    from tripmate.execution import LLM_ACCESS_FAILURE_EVENT
    from tripmate.logs import JsonFormatter

    caplog.set_level(logging.ERROR, logger="tripmate")

    def responder(system, prompt, model):
        return LLMKeyRejected("LLM gateway rejected the key (HTTP 401).")

    _run_job(responder)
    record = next(r for r in caplog.records if r.getMessage() == LLM_ACCESS_FAILURE_EVENT)
    assert json.loads(JsonFormatter().format(record))["msg"] == LLM_ACCESS_FAILURE_EVENT
    monitoring = (Path(__file__).resolve().parents[1] / "deploy" / "ecs" / "monitoring.tf").read_text()
    assert f'{{ $.msg = \\"{LLM_ACCESS_FAILURE_EVENT}\\" }}' in monitoring
