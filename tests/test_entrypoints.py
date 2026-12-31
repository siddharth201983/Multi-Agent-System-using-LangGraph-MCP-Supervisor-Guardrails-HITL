"""The three deployment entry points: SQS worker, AgentCore runtime, BFF Lambda."""

import asyncio
import io
import json
import time

import boto3
import pytest
from botocore.stub import ANY, Stubber
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from tests.test_graph import make_responder
from tripmate import bff, llm
from tripmate.agentcore_app import create_app as create_agentcore_app
from tripmate.execution import GraphRunner
from tripmate.runs import Job, MemoryRunStore, RunService
from tripmate.runtime import Runtime
from tripmate.settings import get_settings
from tripmate.testing import ScriptedLLM
from tripmate.worker import Worker

# ---------- Plan A worker ----------


class FakeSqs:
    def __init__(self, messages):
        self.messages = list(messages)
        self.deleted = []

    def receive_message(self, **kwargs):
        batch, self.messages = (
            self.messages[: kwargs["MaxNumberOfMessages"]],
            self.messages[kwargs["MaxNumberOfMessages"] :],
        )
        return {"Messages": batch}

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)


def test_worker_runs_jobs_deletes_messages_and_drops_junk(fake_tools):
    llm.set_llm(ScriptedLLM(make_responder()))

    async def scenario():
        store = MemoryRunStore()
        svc = RunService(store, quota_runs_per_day=10, quota_active_runs=10)
        run = await svc.create("alice", "Plan 3 days in Tokyo")
        runtime = Runtime(get_settings(), store, svc, runner=GraphRunner(InMemorySaver()))
        job = Job(kind="start", run_id=run.run_id, owner="alice", message="Plan 3 days in Tokyo")
        sqs = FakeSqs(
            [
                {"MessageId": "1", "ReceiptHandle": "r-good", "Body": job.to_json()},
                {"MessageId": "2", "ReceiptHandle": "r-junk", "Body": "{not json"},
            ]
        )
        worker = Worker(runtime, sqs, "https://sqs.example/q", max_concurrent=2)
        stop = asyncio.Event()

        async def stop_when_done():
            while len(sqs.deleted) < 2:
                await asyncio.sleep(0.02)
            stop.set()

        await asyncio.gather(worker.run(stop), stop_when_done())
        return sqs, await store.get(run.run_id)

    sqs, run = asyncio.run(scenario())
    assert sorted(sqs.deleted) == ["r-good", "r-junk"]
    assert run.status == "awaiting_approval"


@pytest.fixture
def fake_tools():
    from tripmate import tools
    from tripmate.testing import FakeTools

    backend = FakeTools()
    tools.set_tools(backend)
    return backend


# ---------- Plan B AgentCore runtime ----------


def test_agentcore_contract_ping_and_background_invocations():
    llm.set_llm(ScriptedLLM(make_responder()))
    with TestClient(create_agentcore_app(get_settings())) as client:
        assert client.get("/ping").json() == {"status": "Healthy"}
        runtime = client.app.state.runtime
        # Create the run through the store the app uses (the BFF does this in Plan B).
        portal_run = client.portal.call(runtime.service.create, "alice", "Plan 3 days in Tokyo")
        job = Job(kind="start", run_id=portal_run.run_id, owner="alice", message="Plan 3 days in Tokyo")

        response = client.post(
            "/invocations",
            content=job.to_json(),
            headers={"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": job.run_id},
        )
        assert response.status_code == 200 and response.json()["accepted"] is True

        deadline = time.time() + 10
        while time.time() < deadline:
            stored = client.portal.call(runtime.store.get, job.run_id)
            if stored.status == "awaiting_approval":
                break
            time.sleep(0.05)
        assert stored.status == "awaiting_approval"
        assert client.get("/ping").json() == {"status": "Healthy"}  # idle again: the session may be recycled


def test_agentcore_rejects_bad_jobs_and_session_mismatch():
    llm.set_llm(ScriptedLLM(make_responder()))
    with TestClient(create_agentcore_app(get_settings())) as client:
        assert client.post("/invocations", content=b"{bad").status_code == 400
        assert client.post("/invocations", json={"kind": "delete", "run_id": "run-1", "owner": "a"}).status_code == 400
        job = Job(kind="start", run_id="run-" + "a" * 32, owner="alice", message="hi")
        response = client.post(
            "/invocations",
            content=job.to_json(),
            headers={"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": "run-" + "b" * 32},
        )
        assert response.status_code == 400


# ---------- Plan B BFF Lambda ----------


def http_event(route, owner="user-1", body=None, run_id=None, token_use="access"):
    event = {
        "routeKey": route,
        "requestContext": {"authorizer": {"jwt": {"claims": {"sub": owner, "token_use": token_use}}}},
        "body": json.dumps(body) if body is not None else None,
        "isBase64Encoded": False,
    }
    if run_id:
        event["pathParameters"] = {"run_id": run_id}
    return event


@pytest.fixture
def lambda_env(monkeypatch):
    monkeypatch.setenv(
        "AGENT_RUNTIME_ARN", "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/tripmate-abc1234567"
    )
    monkeypatch.setenv("AGENT_ENDPOINT", "prod")
    store = MemoryRunStore()
    service = RunService(store, quota_runs_per_day=5, quota_active_runs=5)
    client = boto3.client(
        "bedrock-agentcore", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x"
    )
    monkeypatch.setattr(bff, "_service", service)
    monkeypatch.setattr(bff, "_agentcore", client)
    with Stubber(client) as stubber:
        yield store, stubber
        stubber.assert_no_pending_responses()


def expect_invoke(stubber, run_id=ANY):
    stubber.add_response(
        "invoke_agent_runtime",
        {"response": io.BytesIO(b'{"accepted": true}'), "contentType": "application/json", "statusCode": 200},
        {
            "agentRuntimeArn": ANY,
            "qualifier": "prod",
            "runtimeSessionId": run_id,
            "contentType": "application/json",
            "accept": "application/json",
            "payload": ANY,
        },
    )


def call(event):
    response = bff.handler(event, None)
    return response["statusCode"], json.loads(response["body"])


def test_bff_start_invokes_the_pinned_endpoint_with_the_run_as_session(lambda_env):
    store, stubber = lambda_env
    expect_invoke(stubber)
    status, body = call(http_event("POST /v1/runs", body={"message": "Plan 3 days in Tokyo"}))
    assert status == 202 and body["status"] == "queued"
    assert len(body["run_id"]) >= 33  # AgentCore's minimum session ID length


def test_bff_owner_check_and_approval_flow(lambda_env):
    store, stubber = lambda_env
    expect_invoke(stubber)
    _, run = call(http_event("POST /v1/runs", body={"message": "Plan 3 days in Tokyo"}))
    asyncio.run(store.update(run["run_id"], status="awaiting_approval"))

    status, _ = call(http_event("GET /v1/runs/{run_id}", owner="intruder", run_id=run["run_id"]))
    assert status == 404
    status, _ = call(
        http_event("POST /v1/runs/{run_id}/approval", owner="intruder", run_id=run["run_id"], body={"approved": True})
    )
    assert status == 404

    expect_invoke(stubber, run_id=run["run_id"])
    status, body = call(http_event("POST /v1/runs/{run_id}/approval", run_id=run["run_id"], body={"approved": True}))
    assert status == 202 and body["status"] == "queued"


def test_bff_rejects_id_tokens_and_bad_bodies(lambda_env):
    assert call(http_event("POST /v1/runs", body={"message": "hi"}, token_use="id"))[0] == 401
    assert call(http_event("POST /v1/runs", body={"message": ""}))[0] == 400
    assert call(http_event("POST /v1/runs", body=["not", "an", "object"]))[0] == 400
    assert call(http_event("DELETE /v1/runs/{run_id}", run_id="run-x"))[0] == 404


def test_bff_marks_the_run_failed_when_the_agent_cannot_be_reached(lambda_env):
    store, stubber = lambda_env
    stubber.add_client_error("invoke_agent_runtime", service_error_code="ThrottlingException", http_status_code=429)
    status, body = call(http_event("POST /v1/runs", body={"message": "Plan 3 days in Tokyo"}))
    assert status == 500 and "Reference" in body["error"]
    runs = list(store._runs.values())
    assert runs[0].status == "failed"


def test_bff_refuses_requests_that_skip_cloudfront(lambda_env, monkeypatch):
    monkeypatch.setenv("ORIGIN_VERIFY_SECRET", "s3cret-from-terraform")
    event = http_event("GET /v1/runs/{run_id}", run_id="run-x")
    assert call(event)[0] == 403
    event["headers"] = {"x-origin-verify": "wrong"}
    assert call(event)[0] == 403
    event["headers"] = {"x-origin-verify": "s3cret-from-terraform"}
    assert call(event)[0] == 404  # through the check; the run just doesn't exist
