"""Admin for Plan A's LLM gateway: register the consumers' virtual keys, report spend.

    python -m tripmate.gateway_admin bootstrap   # create, update or rotate the keys (safe to re-run)
    python -m tripmate.gateway_admin spend       # spend per key alias

The gateway is private, so this runs as a one-off ECS task inside the VPC, on
the app image. It reads:

    LLM_GATEWAY_URL            the gateway, e.g. http://litellm.<namespace>:4000
    LLM_GATEWAY_MASTER_KEY     the gateway's admin key
    LLM_GATEWAY_WORKER_KEY     the worker's virtual key (16+ characters)
    LLM_GATEWAY_EVALS_KEY      the eval job's virtual key (16+ characters)
    GATEWAY_WORKER_BUDGET_USD, GATEWAY_WORKER_TPM, GATEWAY_WORKER_RPM   (default 5, 200000, 60)
    GATEWAY_EVALS_BUDGET_USD,  GATEWAY_EVALS_TPM,  GATEWAY_EVALS_RPM    (default 3, 100000, 30)

Terraform generates the keys and stores them in Secrets Manager; this only
registers them with their budgets. Budgets are USD per day (LiteLLM turns
tokens into cost); TPM and RPM are per-minute limits.

Nothing here prints a key: LiteLLM's admin replies echo the full key, so a
reply body is never printed or logged, only an alias and a status.
"""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import SecretStr

MODELS = ["fast", "smart"]
BUDGET_DURATION = "1d"
MIN_KEY_LENGTH = 16  # LiteLLM refuses shorter virtual keys


class GatewayAdminError(RuntimeError):
    """A gateway admin call failed. The message names an alias and a status, never a key."""


@dataclass(frozen=True)
class Consumer:
    alias: str
    key: SecretStr
    max_budget_usd: float
    tpm_limit: int
    rpm_limit: int


def consumers_from_env() -> list[Consumer]:
    """The worker and the eval job, as the one-off task's environment describes them."""
    specs = [
        ("tripmate-worker", "LLM_GATEWAY_WORKER_KEY", "GATEWAY_WORKER", 5.0, 200_000, 60),
        ("tripmate-evals", "LLM_GATEWAY_EVALS_KEY", "GATEWAY_EVALS", 3.0, 100_000, 30),
    ]
    consumers, problems = [], []
    for alias, key_var, prefix, budget, tpm, rpm in specs:
        key = os.environ.get(key_var, "")
        if len(key) < MIN_KEY_LENGTH:
            problems.append(f"{key_var} is missing or shorter than {MIN_KEY_LENGTH} characters.")
            continue
        consumers.append(
            Consumer(
                alias=alias,
                key=SecretStr(key),
                max_budget_usd=float(os.environ.get(f"{prefix}_BUDGET_USD", budget)),
                tpm_limit=int(os.environ.get(f"{prefix}_TPM", tpm)),
                rpm_limit=int(os.environ.get(f"{prefix}_RPM", rpm)),
            )
        )
    if problems:
        raise GatewayAdminError(" ".join(problems))
    return consumers


def _key_body(consumer: Consumer) -> dict[str, Any]:
    return {
        "key": consumer.key.get_secret_value(),
        "key_alias": consumer.alias,
        "max_budget": consumer.max_budget_usd,
        "budget_duration": BUDGET_DURATION,
        "tpm_limit": consumer.tpm_limit,
        "rpm_limit": consumer.rpm_limit,
        "models": MODELS,
    }


def _alias_taken(response: httpx.Response) -> bool:
    if response.status_code != 400:
        return False
    try:
        error = response.json().get("error") or {}
    except ValueError:
        return False
    return isinstance(error, dict) and (
        error.get("param") == "key_alias" or "already exists" in str(error.get("message", ""))
    )


async def _register(client: httpx.AsyncClient, consumer: Consumer) -> str:
    body = _key_body(consumer)
    created = await client.post("/key/generate", json=body)
    if created.status_code == 200:
        return "created"
    if not _alias_taken(created):
        raise GatewayAdminError(f"{consumer.alias}: creating the key failed (HTTP {created.status_code}).")

    # The alias exists. Same key: update its limits, keeping its spend history.
    updated = await client.post("/key/update", json=body)
    if updated.status_code == 200:
        return "updated"
    if updated.status_code != 404:
        raise GatewayAdminError(f"{consumer.alias}: updating the key failed (HTTP {updated.status_code}).")

    # The alias belongs to an older key (Terraform rotated the secret): replace it.
    deleted = await client.post("/key/delete", json={"key_aliases": [consumer.alias]})
    if deleted.status_code != 200:
        raise GatewayAdminError(f"{consumer.alias}: removing the old key failed (HTTP {deleted.status_code}).")
    recreated = await client.post("/key/generate", json=body)
    if recreated.status_code != 200:
        raise GatewayAdminError(f"{consumer.alias}: creating the new key failed (HTTP {recreated.status_code}).")
    return "rotated"


async def bootstrap(client: httpx.AsyncClient, consumers: list[Consumer]) -> list[str]:
    """Create, update or rotate each consumer's key. One status line per alias."""
    return [f"{consumer.alias}: {await _register(client, consumer)}" for consumer in consumers]


async def spend(client: httpx.AsyncClient) -> list[str]:
    """Spend so far per alias. The gateway writes spend to Postgres about once a minute."""
    response = await client.get("/key/list", params={"return_full_object": "true"})
    if response.status_code != 200:
        raise GatewayAdminError(f"Listing the keys failed (HTTP {response.status_code}).")
    keys = response.json().get("keys") or []
    lines = []
    for key in keys:
        if not isinstance(key, dict):
            continue
        alias = key.get("key_alias") or "(no alias)"
        used = float(key.get("spend") or 0)
        budget = key.get("max_budget")
        limit = f"{float(budget):.2f} a day" if budget is not None else "no budget"
        lines.append(f"{alias}: USD {used:.4f} of {limit}")
    return lines


async def _main(command: str) -> list[str]:
    url = os.environ.get("LLM_GATEWAY_URL", "")
    master = os.environ.get("LLM_GATEWAY_MASTER_KEY", "")
    if not url or not master:
        raise GatewayAdminError("Set LLM_GATEWAY_URL and LLM_GATEWAY_MASTER_KEY.")
    headers = {"Authorization": f"Bearer {master}"}
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=30) as client:
        if command == "bootstrap":
            return await bootstrap(client, consumers_from_env())
        return await spend(client)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in ("bootstrap", "spend"):
        print("usage: python -m tripmate.gateway_admin bootstrap|spend", file=sys.stderr)
        return 2
    try:
        lines = asyncio.run(_main(args[0]))
    except GatewayAdminError as exc:
        print(f"gateway_admin: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"gateway_admin: the gateway did not answer ({type(exc).__name__}).", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
