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
