"""The run register: ownership (IDOR), quotas and compare-and-set approval.

DynamoDB requests are checked with botocore's Stubber, which validates every
request against the real service model. The Postgres store runs against a real
database when TRIPMATE_TEST_PG is set (see tests/README.md); otherwise skipped.
"""

import asyncio
import os
import time

import boto3
import pytest
from botocore.stub import ANY, Stubber

from tripmate.runs import (
    STALE_AFTER_S,
    Conflict,
    DynamoRunStore,
    InvalidRequest,
    Job,
    MemoryRunStore,
    PostgresRunStore,
    QuotaExceeded,
    Run,
    RunNotFound,
    RunService,
    new_run_id,
    run_view,
)


def service(store=None, per_day=20, active=2, clock=time.time):
    return RunService(store or MemoryRunStore(), quota_runs_per_day=per_day, quota_active_runs=active, clock=clock)


def test_run_ids_are_server_minted_and_long_enough_for_agentcore():
    run_id = new_run_id()
    assert run_id.startswith("run-") and len(run_id) == 36  # AgentCore needs >= 33
    assert new_run_id() != run_id


def test_only_the_owner_can_read_a_run():
    svc = service()
    run = asyncio.run(svc.create("alice", "Plan 3 days in Tokyo"))
    assert asyncio.run(svc.get("alice", run.run_id)).run_id == run.run_id
    with pytest.raises(RunNotFound):
        asyncio.run(svc.get("bob", run.run_id))  # 404, not 403: don't confirm it exists
    with pytest.raises(RunNotFound):
        asyncio.run(svc.get("alice", "run-does-not-exist"))
    with pytest.raises(RunNotFound):
        asyncio.run(svc.get("alice", "../../etc/passwd"))


def test_only_the_owner_can_approve_and_only_once():
    store = MemoryRunStore()
    svc = service(store)
    run = asyncio.run(svc.create("alice", "Plan 3 days in Tokyo"))
    asyncio.run(store.update(run.run_id, status="awaiting_approval"))

    with pytest.raises(RunNotFound):
        asyncio.run(svc.request_approval("bob", run.run_id, True, ""))
    approved = asyncio.run(svc.request_approval("alice", run.run_id, True, ""))
    assert approved.status == "queued"
    with pytest.raises(Conflict):  # a double click loses the compare-and-set
        asyncio.run(svc.request_approval("alice", run.run_id, True, ""))


def test_rejecting_a_draft_needs_feedback():
    store = MemoryRunStore()
    svc = service(store)
    run = asyncio.run(svc.create("alice", "Plan 3 days in Tokyo"))
    asyncio.run(store.update(run.run_id, status="awaiting_approval"))
    with pytest.raises(InvalidRequest):
        asyncio.run(svc.request_approval("alice", run.run_id, False, "   "))


def test_empty_and_oversized_messages_are_rejected():
    svc = service()
    with pytest.raises(InvalidRequest):
        asyncio.run(svc.create("alice", "   "))
    with pytest.raises(InvalidRequest):
        asyncio.run(svc.create("alice", "x" * 10_001))


def test_daily_quota_is_per_user():
    store = MemoryRunStore()
    svc = service(store, per_day=2, active=10)
    for _ in range(2):
        asyncio.run(svc.create("alice", "Plan a trip"))
    with pytest.raises(QuotaExceeded):
        asyncio.run(svc.create("alice", "Plan a trip"))
    asyncio.run(svc.create("bob", "Plan a trip"))  # bob has his own quota


def test_runs_in_progress_are_capped_but_stale_ones_do_not_count():
    now = [1_000_000.0]
    store = MemoryRunStore()
    svc = service(store, per_day=10, active=1, clock=lambda: now[0])
    first = asyncio.run(svc.create("alice", "Plan a trip"))
    with pytest.raises(QuotaExceeded):
        asyncio.run(svc.create("alice", "Plan another"))
    # The first run stops making progress (worker died): it stops counting,
    # and reading it says it failed instead of spinning forever.
    now[0] += STALE_AFTER_S + 1
    asyncio.run(svc.create("alice", "Plan another"))
    assert asyncio.run(svc.get("alice", first.run_id)).status == "failed"


def test_concurrent_quota_requests_cannot_overshoot():
    async def scenario():
        store = MemoryRunStore()
        results = await asyncio.gather(*(store.consume_daily_quota("alice", "2026-12-31", 3) for _ in range(10)))
        return sum(results)

    assert asyncio.run(scenario()) == 3


def test_run_view_hides_the_owner():
    run = Run(run_id="run-x", owner="alice", status="queued", created_at=1.0, updated_at=1.0)
    assert "owner" not in run_view(run)


def test_jobs_round_trip_and_reject_junk():
    job = Job(kind="resume", run_id=new_run_id(), owner="alice", approved=True, feedback="ok")
    assert Job.from_dict(__import__("json").loads(job.to_json())) == job
    for junk in ({"kind": "delete", "run_id": "run-1", "owner": "a"}, {"kind": "start", "run_id": "x", "owner": "a"}):
        with pytest.raises(InvalidRequest):
            Job.from_dict(junk)


# ---------- DynamoDB (request shapes validated by botocore's Stubber) ----------


@pytest.fixture
def dynamo():
    client = boto3.client("dynamodb", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    with Stubber(client) as stubber:
        yield DynamoRunStore("tripmate-runs", "us-east-1", client=client), stubber
        stubber.assert_no_pending_responses()


def test_dynamo_create_refuses_to_overwrite(dynamo):
    store, stubber = dynamo
    run = Run(run_id="run-1", owner="alice", status="queued", created_at=10.5, updated_at=10.5, expires_at=99)
    stubber.add_response(
        "put_item",
        {},
        {"TableName": "tripmate-runs", "Item": ANY, "ConditionExpression": "attribute_not_exists(pk)"},
    )
    stubber.add_client_error("put_item", service_error_code="ConditionalCheckFailedException")
    asyncio.run(store.create(run))
    with pytest.raises(Conflict):
        asyncio.run(store.create(run))


def test_dynamo_get_round_trips_a_run(dynamo):
    store, stubber = dynamo
    run = Run(
        run_id="run-1",
        owner="alice",
        status="completed",
        created_at=10,
        updated_at=20,
        progress=["supervisor", "hotel_agent"],
        result={"answer": "hi", "usage": {"llm_calls": 2}},
        expires_at=99,
    )
    stubber.add_response(
        "get_item",
        {"Item": DynamoRunStore._item(run)},
        {
            "TableName": "tripmate-runs",
            "Key": {"pk": {"S": "RUN#run-1"}},
            "ConsistentRead": True,
        },
    )
    assert asyncio.run(store.get("run-1")) == run


def test_dynamo_update_is_a_compare_and_set(dynamo):
    store, stubber = dynamo
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "tripmate-runs",
            "Key": {"pk": {"S": "RUN#run-1"}},
            "UpdateExpression": "SET #f0 = :v0, #f1 = :v1",
            "ConditionExpression": "attribute_exists(pk) AND #status IN (:e0)",
            "ExpressionAttributeNames": {"#f0": "status", "#f1": "updated_at", "#status": "status"},
            "ExpressionAttributeValues": {
                ":v0": {"S": "queued"},
                ":v1": {"N": "50"},
                ":e0": {"S": "awaiting_approval"},
            },
        },
    )
    stubber.add_client_error("update_item", service_error_code="ConditionalCheckFailedException")
    assert asyncio.run(store.update("run-1", expected_status=("awaiting_approval",), status="queued", updated_at=50))
    assert not asyncio.run(
        store.update("run-1", expected_status=("awaiting_approval",), status="queued", updated_at=50)
    )


def test_dynamo_update_can_store_results_and_clear_errors(dynamo):
    store, stubber = dynamo
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "tripmate-runs",
            "Key": {"pk": {"S": "RUN#run-1"}},
            "UpdateExpression": "SET #f0 = :v0 REMOVE #f1",
            "ConditionExpression": "attribute_exists(pk)",
            "ExpressionAttributeNames": {"#f0": "result_json", "#f1": "error"},
            "ExpressionAttributeValues": {":v0": {"S": '{"answer": "x"}'}},
        },
    )
    assert asyncio.run(store.update("run-1", result={"answer": "x"}, error=None))


def test_dynamo_quota_is_an_atomic_conditional_increment(dynamo):
    store, stubber = dynamo
    expected = {
        "TableName": "tripmate-runs",
        "Key": {"pk": {"S": "QUOTA#alice#2026-12-31"}},
        "UpdateExpression": "ADD used :one SET expires_at = :ttl",
        "ConditionExpression": "attribute_not_exists(used) OR used < :limit",
        "ExpressionAttributeValues": {":one": {"N": "1"}, ":limit": {"N": "20"}, ":ttl": ANY},
    }
    stubber.add_response("update_item", {}, expected)
    stubber.add_client_error("update_item", service_error_code="ConditionalCheckFailedException")
    assert asyncio.run(store.consume_daily_quota("alice", "2026-12-31", 20)) is True
    assert asyncio.run(store.consume_daily_quota("alice", "2026-12-31", 20)) is False


def test_dynamo_progress_and_active_count(dynamo):
    store, stubber = dynamo
    stubber.add_response(
        "update_item",
        {},
        {
            "TableName": "tripmate-runs",
            "Key": {"pk": {"S": "RUN#run-1"}},
            "UpdateExpression": ANY,
            "ExpressionAttributeValues": ANY,
        },
    )
    stubber.add_response(
        "query",
        {"Count": 1, "ScannedCount": 3, "Items": []},
        {
            "TableName": "tripmate-runs",
            "IndexName": "owner-created-index",
            "KeyConditionExpression": ANY,
            "FilterExpression": ANY,
            "ExpressionAttributeNames": ANY,
            "ExpressionAttributeValues": ANY,
            "Select": "COUNT",
        },
    )
    asyncio.run(store.append_progress("run-1", "hotel_agent"))
    assert asyncio.run(store.count_active("alice", 1000)) == 1


# ---------- Postgres (real database, opt-in) ----------

PG = os.environ.get("TRIPMATE_TEST_PG", "")
needs_pg = pytest.mark.skipif(not PG, reason="set TRIPMATE_TEST_PG to a throwaway Postgres to run")


@needs_pg
def test_postgres_store_end_to_end():
    async def scenario():
        store = PostgresRunStore(PG)
        await store.open()
        try:
            svc = service(store, per_day=2, active=5)
            owner = f"pg-{new_run_id()}"
            run = await svc.create(owner, "Plan 3 days in Tokyo")
            await store.append_progress(run.run_id, "supervisor")
            await store.append_progress(run.run_id, "hotel_agent")
            assert await store.update(run.run_id, expected_status=("running",), status="failed") is False
            assert await store.update(run.run_id, status="awaiting_approval", result={"answer": "draft"})
            got = await svc.get(owner, run.run_id)
            assert got.progress == ["supervisor", "hotel_agent"] and got.result == {"answer": "draft"}
            with pytest.raises(RunNotFound):
                await svc.get("someone-else", run.run_id)
            await svc.request_approval(owner, run.run_id, True, "")
            with pytest.raises(Conflict):
                await svc.request_approval(owner, run.run_id, True, "")
            await svc.create(owner, "second")
            with pytest.raises(QuotaExceeded):
                await svc.create(owner, "third")
            # The atomic increment holds under concurrency.
            racer = f"pg-race-{new_run_id()}"
            wins = await asyncio.gather(*(store.consume_daily_quota(racer, "2026-12-31", 3) for _ in range(10)))
            assert sum(wins) == 3
        finally:
            await store.close()

    asyncio.run(scenario())


@needs_pg
def test_postgres_stores_can_start_at_the_same_time():
    """API and worker tasks start together: schema creation must not collide."""

    async def scenario():
        stores = [PostgresRunStore(PG) for _ in range(4)]
        await asyncio.gather(*(s.open() for s in stores))
        await asyncio.gather(*(s.close() for s in stores))

    asyncio.run(scenario())
