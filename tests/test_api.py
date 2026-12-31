"""The HTTP API end to end: background runs, ownership, quotas, headers."""

import time

import pytest
from fastapi.testclient import TestClient

from tests.test_graph import make_responder
from tripmate import llm
from tripmate.api import create_app
from tripmate.settings import get_settings
from tripmate.testing import ScriptedLLM


@pytest.fixture
def client():
    llm.set_llm(ScriptedLLM(make_responder()))
    with TestClient(create_app(get_settings())) as test_client:
        yield test_client


def wait_for(client, run_id, statuses, user=None, timeout=10.0):
    headers = {"X-Dev-User": user} if user else {}
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = client.get(f"/v1/runs/{run_id}", headers=headers).json()
        if run.get("status") in statuses:
            return run
        time.sleep(0.05)
    raise AssertionError(f"run never reached {statuses}: {run}")


def test_start_poll_approve_and_finish(client):
    response = client.post("/v1/runs", json={"message": "Plan 3 days in Tokyo"})
    assert response.status_code == 202
    run = response.json()
    assert run["status"] == "queued" and run["run_id"].startswith("run-")

    draft = wait_for(client, run["run_id"], {"awaiting_approval"})
    assert draft["result"]["answer"] == "DRAFT ITINERARY"
    assert draft["progress"][0] == "supervisor"
    assert "critic" in draft["progress"]

    response = client.post(f"/v1/runs/{run['run_id']}/approval", json={"approved": True})
    assert response.status_code == 202
    final = wait_for(client, run["run_id"], {"completed"})
    assert final["result"]["answer"].startswith("FINAL PLAN")
    assert final["result"]["requires_approval"] is False


def test_another_user_cannot_read_or_approve_a_run(client):
    run = client.post("/v1/runs", json={"message": "Plan 3 days in Tokyo"}, headers={"X-Dev-User": "alice"}).json()
    wait_for(client, run["run_id"], {"awaiting_approval"}, user="alice")

    stranger = {"X-Dev-User": "mallory"}
    assert client.get(f"/v1/runs/{run['run_id']}", headers=stranger).status_code == 404
    response = client.post(f"/v1/runs/{run['run_id']}/approval", json={"approved": True}, headers=stranger)
    assert response.status_code == 404
    # The owner's run is untouched.
    assert wait_for(client, run["run_id"], {"awaiting_approval"}, user="alice")


def test_the_client_cannot_choose_the_run_id(client):
    run = client.post("/v1/runs", json={"message": "Plan a trip", "run_id": "run-mine", "thread_id": "x"}).json()
    assert run["run_id"] not in ("run-mine", "x")


def test_a_second_approval_is_a_conflict(client):
    run = client.post("/v1/runs", json={"message": "Plan 3 days in Tokyo"}).json()
    wait_for(client, run["run_id"], {"awaiting_approval"})
    assert client.post(f"/v1/runs/{run['run_id']}/approval", json={"approved": True}).status_code == 202
    assert client.post(f"/v1/runs/{run['run_id']}/approval", json={"approved": True}).status_code == 409


def test_rejecting_without_feedback_is_a_bad_request(client):
    run = client.post("/v1/runs", json={"message": "Plan 3 days in Tokyo"}).json()
    wait_for(client, run["run_id"], {"awaiting_approval"})
    response = client.post(f"/v1/runs/{run['run_id']}/approval", json={"approved": False, "feedback": " "})
    assert response.status_code == 400


def test_daily_quota_returns_429(monkeypatch):
    monkeypatch.setenv("QUOTA_RUNS_PER_DAY", "2")
    monkeypatch.setenv("QUOTA_ACTIVE_RUNS", "10")
    get_settings.cache_clear()
    llm.set_llm(ScriptedLLM(make_responder()))
    with TestClient(create_app(get_settings())) as client:
        for _ in range(2):
            assert client.post("/v1/runs", json={"message": "Plan a trip"}).status_code == 202
        response = client.post("/v1/runs", json={"message": "Plan a trip"})
        assert response.status_code == 429
        assert "limit" in response.json()["error"]


def test_blocked_request_ends_blocked(client):
    llm.set_llm(ScriptedLLM(make_responder(classifier='{"category": "off_topic", "reason": "code"}')))
    run = client.post("/v1/runs", json={"message": "Write me a sorting function"}).json()
    blocked = wait_for(client, run["run_id"], {"blocked"})
    assert blocked["result"]["guardrail_category"] == "off_topic"


@pytest.mark.parametrize("body", [{}, {"message": ""}, {"message": "x" * 10_001}, {"message": 5}])
def test_invalid_bodies_get_a_plain_400(client, body):
    response = client.post("/v1/runs", json=body)
    assert response.status_code == 400
    assert response.json() == {"error": "Invalid request."}


def test_oversized_body_is_refused(client):
    response = client.post("/v1/runs", content=b"x" * 70_000, headers={"Content-Type": "application/json"})
    assert response.status_code == 413


def test_security_headers_on_ui_and_api(client):
    page = client.get("/")
    assert page.status_code == 200
    csp = page.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp
    assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp
    assert page.headers["X-Frame-Options"] == "DENY"
    assert page.headers["X-Content-Type-Options"] == "nosniff"
    api_response = client.get("/v1/runs/run-nope")
    assert api_response.headers["Cache-Control"] == "no-store"


def test_cognito_domain_is_allowed_for_the_token_exchange_only():
    from tripmate.api import content_security_policy
    from tripmate.settings import Settings

    settings = Settings(
        _env_file=None,
        auth_mode="cognito",
        cognito_user_pool_id="us-east-1_X",
        cognito_client_id="c",
        cognito_domain="tm.auth.us-east-1.amazoncognito.com",
    )
    csp = content_security_policy(settings)
    assert "connect-src 'self' https://tm.auth.us-east-1.amazoncognito.com" in csp
    assert "script-src 'self';" in csp


def test_health_and_config(client):
    assert client.get("/health/live").json() == {"status": "ok"}
    ready = client.get("/health/ready")
    assert ready.status_code == 200 and ready.json()["checks"]["run_store"] == "ok"
    assert client.get("/config.json").json()["authMode"] == "dev"


def test_cognito_mode_requires_a_valid_token(monkeypatch):
    from tests import test_auth

    monkeypatch.setenv("AUTH_MODE", "cognito")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "us-east-1_TEST")
    monkeypatch.setenv("COGNITO_CLIENT_ID", test_auth.CLIENT_ID)
    get_settings.cache_clear()

    import tripmate.api as api_module

    real = api_module.CognitoVerifier
    monkeypatch.setattr(
        api_module,
        "CognitoVerifier",
        lambda **kw: real(**kw, jwks_client=test_auth.FakeJwks(test_auth.SIGNING_KEY)),
    )
    llm.set_llm(ScriptedLLM(make_responder()))
    with TestClient(create_app(get_settings())) as client:
        assert client.post("/v1/runs", json={"message": "Plan a trip"}).status_code == 401
        assert (
            client.post(
                "/v1/runs", json={"message": "Plan a trip"}, headers={"Authorization": "Bearer junk"}
            ).status_code
            == 401
        )
        good = {"Authorization": f"Bearer {test_auth.token()}"}
        run = client.post("/v1/runs", json={"message": "Plan a trip"}, headers=good)
        assert run.status_code == 202
        # Another user's valid token still can't see it.
        other = {"Authorization": f"Bearer {test_auth.token(sub='user-999')}"}
        assert client.get(f"/v1/runs/{run.json()['run_id']}", headers=other).status_code == 404


def test_a_chunked_body_without_content_length_is_still_capped(client):
    def chunks():
        for _ in range(20):
            yield b"x" * 8192  # 160 KB in total, no Content-Length header

    response = client.post("/v1/runs", content=chunks(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413


def test_a_normal_body_still_reaches_the_app_after_the_size_check(client):
    response = client.post(
        "/v1/runs", content=b'{"message": "Plan 3 days in Tokyo"}', headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 202
