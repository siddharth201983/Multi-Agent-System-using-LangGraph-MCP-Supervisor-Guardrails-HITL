"""gateway_admin: registers the Plan A consumers' virtual keys and reports spend.

The gateway is replaced with httpx.MockTransport. Reply shapes are the ones
LiteLLM 1.110.4 returned in the 2027-01-01 local checks (duplicate alias: 400
with param "key_alias"; update of an unknown key: 404; delete by alias: 200).
"""

import asyncio
import json
import logging

import httpx
import pytest
from pydantic import SecretStr

from tripmate.gateway_admin import Consumer, GatewayAdminError, bootstrap, consumers_from_env, spend

WORKER_KEY = "sk-worker-test-key-0123456789abcdef"
EVALS_KEY = "sk-evals-test-key-0123456789abcdef"
ALIAS_TAKEN = {
    "error": {
        "message": "Key with alias 'tripmate-worker' already exists. Unique key aliases across all keys are required.",
        "type": "bad_request_error",
        "param": "key_alias",
        "code": "400",
    }
}


def _consumers():
    return [
        Consumer("tripmate-worker", SecretStr(WORKER_KEY), 5.0, 200_000, 60),
        Consumer("tripmate-evals", SecretStr(EVALS_KEY), 3.0, 100_000, 30),
    ]


def _run(handler, coro_factory):
    async def go():
        async with httpx.AsyncClient(base_url="http://gateway.test:4000", transport=httpx.MockTransport(handler)) as c:
            return await coro_factory(c)

    return asyncio.run(go())


def _echo_key(request):
    body = json.loads(request.content)
    return httpx.Response(200, json={"key": body.get("key"), "key_alias": body.get("key_alias"), "token": "abc123"})


def test_bootstrap_creates_keys():
    calls = []

    def handler(request):
        calls.append((request.url.path, json.loads(request.content)))
        return _echo_key(request)

    lines = _run(handler, lambda c: bootstrap(c, _consumers()))

    assert lines == ["tripmate-worker: created", "tripmate-evals: created"]
    assert [path for path, _ in calls] == ["/key/generate", "/key/generate"]
    worker = calls[0][1]
    assert worker["key"] == WORKER_KEY and worker["key_alias"] == "tripmate-worker"
    assert (worker["max_budget"], worker["budget_duration"]) == (5.0, "1d")
    assert (worker["tpm_limit"], worker["rpm_limit"]) == (200_000, 60)
    assert worker["models"] == ["fast", "smart"]
    assert worker["allowed_routes"] == ["/v1/messages"]  # no other LiteLLM route, not even Bedrock pass-through
    assert calls[1][1]["max_budget"] == 3.0


def test_bootstrap_updates_existing_key():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/key/generate":
            return httpx.Response(400, json=ALIAS_TAKEN)
        return _echo_key(request)

    lines = _run(handler, lambda c: bootstrap(c, _consumers()[:1]))

    assert lines == ["tripmate-worker: updated"]
    assert calls == ["/key/generate", "/key/update"]


def test_bootstrap_rotates_key_when_alias_has_old_key():
    calls = []
    generated = []

    def handler(request):
        calls.append(request.url.path)
        body = json.loads(request.content)
        if request.url.path == "/key/generate":
            if not generated:
                generated.append(1)
                return httpx.Response(400, json=ALIAS_TAKEN)
            return _echo_key(request)
        if request.url.path == "/key/update":
            return httpx.Response(404, json={"error": {"message": "Key not found.", "type": "not_found_error"}})
        assert body == {"key_aliases": ["tripmate-worker"]}
        return httpx.Response(200, json={"deleted_keys": ["tripmate-worker"]})

    lines = _run(handler, lambda c: bootstrap(c, _consumers()[:1]))

    assert lines == ["tripmate-worker: rotated"]
    assert calls == ["/key/generate", "/key/update", "/key/delete", "/key/generate"]


def test_bootstrap_never_logs_keys(caplog, capsys):
    caplog.set_level(logging.DEBUG)

    def handler(request):
        return httpx.Response(500, json={"error": {"message": f"boom for {json.loads(request.content)['key']}"}})

    with pytest.raises(GatewayAdminError) as info:
        _run(handler, lambda c: bootstrap(c, _consumers()))

    captured = capsys.readouterr()
    everything = str(info.value) + caplog.text + captured.out + captured.err
    assert WORKER_KEY not in everything and EVALS_KEY not in everything
    assert "tripmate-worker" in str(info.value) and "500" in str(info.value)


def test_spend_reports_alias_and_spend_only():
    def handler(request):
        assert request.url.path == "/key/list"
        keys = [
            {
                "key_alias": "tripmate-worker",
                "spend": 0.0123,
                "max_budget": 5.0,
                "token": "hash1",
                "key_name": "sk-...cdef",
                "key": WORKER_KEY,
            },
            {"key_alias": "tripmate-evals", "spend": 0, "max_budget": 3.0, "token": "hash2", "key_name": "sk-...9abc"},
        ]
        return httpx.Response(200, json={"keys": keys})

    lines = _run(handler, spend)

    assert lines == ["tripmate-worker: USD 0.0123 of 5.00 a day", "tripmate-evals: USD 0.0000 of 3.00 a day"]
    assert not any("sk-" in line or "hash" in line for line in lines)


def test_consumers_from_env(monkeypatch):
    monkeypatch.setenv("LLM_GATEWAY_WORKER_KEY", WORKER_KEY)
    monkeypatch.setenv("LLM_GATEWAY_EVALS_KEY", EVALS_KEY)
    monkeypatch.setenv("GATEWAY_EVALS_BUDGET_USD", "1.5")

    worker, evals = consumers_from_env()

    assert (worker.alias, worker.key.get_secret_value(), worker.max_budget_usd) == ("tripmate-worker", WORKER_KEY, 5.0)
    assert (worker.tpm_limit, worker.rpm_limit) == (200_000, 60)
    assert (evals.alias, evals.max_budget_usd, evals.tpm_limit, evals.rpm_limit) == ("tripmate-evals", 1.5, 100_000, 30)


def test_consumers_from_env_refuses_short_or_missing_keys(monkeypatch):
    monkeypatch.setenv("LLM_GATEWAY_WORKER_KEY", "sk-too-short")
    monkeypatch.delenv("LLM_GATEWAY_EVALS_KEY", raising=False)

    with pytest.raises(GatewayAdminError) as info:
        consumers_from_env()

    assert "LLM_GATEWAY_WORKER_KEY" in str(info.value) or "LLM_GATEWAY_EVALS_KEY" in str(info.value)
    assert "sk-too-short" not in str(info.value)


def _anthropic_reply():
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "fast",
        "content": [{"type": "text", "text": "OK"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 2},
    }


def _model_client(model_handler, seen_keys):
    """GatewayLLM with the throwaway key, its HTTP replaced: the probe goes through the app's own client."""
    import anthropic
    import httpx2

    from tripmate.llm import GatewayLLM

    def make(key):
        seen_keys.append(key)
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(model_handler))
        return GatewayLLM(
            client=anthropic.AsyncAnthropic(
                base_url="http://gateway.test:4000", api_key=key, http_client=http, max_retries=0
            )
        )

    return make


def test_budget_check_passes_when_the_gateway_refuses():
    import httpx2

    from tripmate.gateway_admin import budget_check

    calls, keys = [], []

    def admin(request):
        calls.append(request.url.path)
        if request.url.path == "/key/generate":
            body = json.loads(request.content)
            assert body["max_budget"] < 0.001 and body["key_alias"].startswith("budget-check-")
            assert body["allowed_routes"] == ["/v1/messages"]
            return httpx.Response(200, json={"key_alias": body["key_alias"]})
        assert request.url.path == "/key/delete"
        return httpx.Response(200, json={"deleted_keys": ["x"]})

    def model(request):
        calls.append(request.url.path)
        if calls.count("/v1/messages") == 1:
            return httpx2.Response(200, json=_anthropic_reply())
        return httpx2.Response(
            422,
            json={
                "error": {"message": "Budget has been exceeded! (sk-...abcd)", "litellm_error_type": "budget_exceeded"}
            },
        )

    line = _run(admin, lambda c: budget_check(c, make_client=_model_client(model, keys)))

    assert "refused" in line and "budget_exceeded" in line and "sk-" not in line
    assert calls == ["/key/generate", "/v1/messages", "/v1/messages", "/key/delete"]
    assert len(keys) == 1 and keys[0].startswith("sk-")  # the throwaway key, made here and never printed


def test_budget_check_fails_when_budgets_are_not_enforced():
    import httpx2

    from tripmate.gateway_admin import budget_check

    calls, keys = [], []

    def admin(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={})

    def model(request):
        calls.append(request.url.path)
        return httpx2.Response(200, json=_anthropic_reply())

    with pytest.raises(GatewayAdminError) as info:
        _run(admin, lambda c: budget_check(c, make_client=_model_client(model, keys)))

    assert "not enforced" in str(info.value)
    assert calls[-1] == "/key/delete"  # the throwaway key is always removed


# ---- db-setup: LiteLLM gets its own Postgres role, limited to schema "litellm" ----
import os  # noqa: E402

PG = os.environ.get("TRIPMATE_TEST_PG", "")
needs_pg = pytest.mark.skipif(not PG, reason="set TRIPMATE_TEST_PG to a throwaway Postgres to run")


def test_db_setup_statements_create_a_limited_role():
    from tripmate.gateway_admin import db_setup_statements

    rendered = [s.as_string() for s in db_setup_statements("pa'ss")]
    text = "\n".join(rendered)
    assert "CREATE ROLE litellm" in text and "NOSUPERUSER" in text
    assert "PASSWORD 'pa''ss'" in text  # quoted as a literal, never pasted in raw
    assert "CREATE SCHEMA IF NOT EXISTS litellm" in text
    assert "GRANT USAGE, CREATE ON SCHEMA litellm TO litellm" in text
    assert "ALTER ROLE litellm SET search_path = litellm" in text


@needs_pg
def test_db_setup_role_can_use_its_schema_but_not_the_apps_tables():
    import psycopg

    from tripmate.gateway_admin import db_setup

    with psycopg.connect(PG, autocommit=True) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS public.gateway_isolation_probe (id int)")
        db_setup(conn, "litellm-test-password-123")
        db_setup(conn, "litellm-test-password-123")  # idempotent
        params = psycopg.conninfo.conninfo_to_dict(PG)
    params.update(user="litellm", password="litellm-test-password-123")
    with psycopg.connect(**params, autocommit=True) as role:
        role.execute("CREATE TABLE IF NOT EXISTS litellm.probe (id int)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            role.execute("SELECT * FROM public.gateway_isolation_probe")


@needs_pg
def test_db_setup_is_safe_when_two_gateway_tasks_start_together():
    import threading

    import psycopg

    from tripmate.gateway_admin import db_setup

    with psycopg.connect(PG, autocommit=True) as conn:  # start from nothing
        conn.execute("DROP SCHEMA IF EXISTS litellm CASCADE")
        conn.execute("DROP ROLE IF EXISTS litellm")
    errors = []

    def start():
        try:
            with psycopg.connect(PG, autocommit=True) as conn:
                db_setup(conn, "litellm-test-password-123")
        except Exception as exc:  # noqa: BLE001 - the test records any failure
            errors.append(type(exc).__name__)

    threads = [threading.Thread(target=start) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
