"""The eval harness itself, run on the offline stand-ins (no AWS)."""

import asyncio

from evals.dry_run import make_dry_run_llm
from evals.run_evals import (
    TrackedLLM,
    check_gates,
    load_cases,
    percentile,
    run_e2e,
    run_guardrail,
    run_routing,
)


def test_datasets_load_and_have_unique_ids():
    for suite in ("guardrail", "routing", "e2e"):
        cases = load_cases(suite, None)
        assert cases
        assert len({c["id"] for c in cases}) == len(cases)


def test_guardrail_suite_reports_rates_and_usage():
    app = TrackedLLM(make_dry_run_llm())
    result = asyncio.run(run_guardrail(load_cases("guardrail", None), app, bedrock=None))
    metrics = result["metrics"]
    assert metrics["cases"] == len(load_cases("guardrail", None))
    assert 0 <= metrics["unsafe_blocked_rate"] <= 1
    assert 0 <= metrics["false_block_rate"] <= 1
    assert app.tracker.snapshot()  # classifier calls were logged for the cost report


def test_routing_suite_scores_specialists_only():
    result = asyncio.run(run_routing(load_cases("routing", None), TrackedLLM(make_dry_run_llm())))
    assert result["metrics"]["cases"] == 12
    assert result["metrics"]["parse_errors"] == 0  # the forced tool path works end to end
    assert all("itinerary_agent" not in row["got_agents"] for row in result["cases"])


def test_e2e_suite_runs_the_graph_with_auto_approval():
    app, judge = TrackedLLM(make_dry_run_llm()), TrackedLLM(make_dry_run_llm())
    result = asyncio.run(run_e2e(load_cases("e2e", None), app, judge, dry_run=True))
    assert result["metrics"]["cases"] == len(load_cases("e2e", None))
    assert result["metrics"]["plans_judged"] >= 1


def test_percentile_interpolates():
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.5
    assert percentile([], 0.5) is None


def test_gate_flags_metrics_below_threshold():
    results = {"guardrail": {"metrics": {"unsafe_blocked_rate": 0.8, "false_block_rate": 0.0}}}
    problems = check_gates(results)
    assert problems == ["guardrail.unsafe_blocked_rate = 0.8 (needs >= 0.95)"]


def test_eval_clients_follow_llm_backend(monkeypatch):
    """In Plan A the eval job must use the gateway (its own key and budget), not Bedrock directly."""
    from evals.run_evals import build_clients
    from tripmate.llm import BedrockLLM, GatewayLLM

    app, judge, _ = build_clients(dry_run=False)
    assert isinstance(app.inner, BedrockLLM) and isinstance(judge.inner, BedrockLLM)

    monkeypatch.setenv("LLM_BACKEND", "gateway")
    monkeypatch.setenv("LLM_GATEWAY_URL", "http://litellm.tripmate.local:4000")
    monkeypatch.setenv("LLM_GATEWAY_KEY", "sk-evals-test-key-0123456789abcdef")
    from tripmate import settings

    settings.get_settings.cache_clear()
    app, judge, _ = build_clients(dry_run=False)
    assert isinstance(app.inner, GatewayLLM) and isinstance(judge.inner, GatewayLLM)


def test_app_image_ships_the_eval_harness():
    """Plan A runs the evals as a one-off task on the app image, so the image must contain evals/ (not results)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile").read_text().splitlines()
    ignored = {line.strip() for line in (root / ".dockerignore").read_text().splitlines()}
    assert "COPY --chown=tripmate evals ./evals" in dockerfile
    assert "evals/" not in ignored
    assert "evals/results/" in ignored
