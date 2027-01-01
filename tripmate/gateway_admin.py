"""Admin for Plan A's LLM gateway: register the consumers' virtual keys, report spend.

    python -m tripmate.gateway_admin bootstrap      # create, update or rotate the keys (safe to re-run)
    python -m tripmate.gateway_admin spend          # spend per key alias
    python -m tripmate.gateway_admin budget-check   # prove the gateway refuses an over-budget key
    python -m tripmate.gateway_admin db-setup       # LiteLLM's own Postgres role, limited to its schema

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

db-setup runs as an init container in the gateway's task, with the master
database credentials (DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD,
DB_SSLMODE) and LITELLM_DB_PASSWORD. It gives LiteLLM a role of its own that
can create tables in schema "litellm" and cannot read the app's tables, so the
gateway itself never holds the master credentials.

Nothing here prints a key: LiteLLM's admin replies echo the full key, so a
reply body is never printed or logged, only an alias and a status.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from psycopg import sql
from pydantic import SecretStr

if TYPE_CHECKING:
    from tripmate.llm import SupportsComplete

MODELS = ["fast", "smart"]
# A consumer key may call the Anthropic Messages route and nothing else: no other
# LiteLLM API, no Bedrock pass-through (checked against LiteLLM 1.110.4: 403).
ALLOWED_ROUTES = ["/v1/messages"]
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
        "allowed_routes": ALLOWED_ROUTES,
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


async def budget_check(
    client: httpx.AsyncClient,
    *,
    model: str = "fast",
    attempts: int = 3,
    make_client: Callable[[str], SupportsComplete] | None = None,
) -> str:
    """Prove the gateway enforces budgets: a throwaway key with a tiny budget must be refused.

    The probe goes through the app's own GatewayLLM, so it also proves the app
    turns the refusal into LLMBudgetExhausted. The first call goes through
    (budgets are checked against the spend so far), a later one must be
    refused. Costs a few tokens of Haiku. The throwaway key is made here, never
    printed, and always deleted.
    """
    from tripmate.llm import GatewayLLM, LLMBudgetExhausted, LLMError

    alias = f"budget-check-{secrets.token_hex(4)}"
    key = f"sk-{secrets.token_hex(20)}"
    created = await client.post(
        "/key/generate",
        json={
            "key": key,
            "key_alias": alias,
            "max_budget": 0.0000001,
            "models": MODELS,
            "allowed_routes": ALLOWED_ROUTES,
        },
    )
    if created.status_code != 200:
        raise GatewayAdminError(f"budget check: creating the throwaway key failed (HTTP {created.status_code}).")
    try:
        gateway = make_client(key) if make_client else GatewayLLM(base_url=str(client.base_url), api_key=key)
        for attempt in range(1, attempts + 1):
            try:
                await gateway.complete("Reply with one word.", "Say OK.", model=model, max_tokens=5)
            except LLMBudgetExhausted:
                return f"budget check: call {attempt} was refused with budget_exceeded, as it should be"
            except LLMError as exc:
                raise GatewayAdminError(f"budget check: the gateway failed the call ({type(exc).__name__}).") from None
        raise GatewayAdminError(f"budget check: {attempts} calls went through a tiny budget: budgets are not enforced.")
    finally:
        await client.post("/key/delete", json={"key_aliases": [alias]})


def _litellm_error_type(response: httpx.Response) -> str:
    try:
        error = response.json().get("error") or {}
    except ValueError:
        return ""
    return str(error.get("litellm_error_type", "")) if isinstance(error, dict) else ""


DB_ROLE_SETUP = [
    # A login role with no special powers; created once, its password reset on every run (rotation).
    "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'litellm') THEN "
    "CREATE ROLE litellm LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE; END IF; END $$",
    None,  # ALTER ROLE ... PASSWORD, built with a quoted literal below
    # The schema belongs to the master user; LiteLLM may only use it and create its tables there.
    # (On RDS the master user is not a superuser, so it can't hand the schema itself to another role.)
    "CREATE SCHEMA IF NOT EXISTS litellm",
    "GRANT USAGE, CREATE ON SCHEMA litellm TO litellm",
    "ALTER ROLE litellm SET search_path = litellm",
]


def db_setup_statements(password: str) -> list[sql.Composable]:
    statements: list[sql.Composable] = []
    for text in DB_ROLE_SETUP:
        if text is None:
            statements.append(sql.SQL("ALTER ROLE litellm WITH LOGIN PASSWORD {}").format(sql.Literal(password)))
        else:
            statements.append(sql.SQL(text))  # fixed text, no user input
    return statements


# Serialises db-setup when two gateway tasks start at once (ha = true): concurrent
# ALTER ROLE / GRANT on one role fail with "tuple concurrently updated".
DB_SETUP_LOCK_ID = 4_220_013  # next to the app's schema locks (4_220_011, 4_220_012)


def db_setup(conn: Any, password: str) -> None:
    """Create or refresh LiteLLM's role and schema. Safe to run on every gateway start."""
    conn.execute("SELECT pg_advisory_lock(%s)", (DB_SETUP_LOCK_ID,))
    try:
        for statement in db_setup_statements(password):
            conn.execute(statement)
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (DB_SETUP_LOCK_ID,))


def _db_setup_from_env() -> str:
    import psycopg

    names = ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD", "LITELLM_DB_PASSWORD")
    values = {name: os.environ.get(name, "") for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise GatewayAdminError("db-setup: missing " + ", ".join(missing) + " (values are never printed).")
    if len(values["LITELLM_DB_PASSWORD"]) < MIN_KEY_LENGTH:
        raise GatewayAdminError(f"db-setup: LITELLM_DB_PASSWORD is shorter than {MIN_KEY_LENGTH} characters.")
    try:
        with psycopg.connect(
            host=values["DB_HOST"],
            port=os.environ.get("DB_PORT", "5432"),
            dbname=values["DB_NAME"],
            user=values["DB_USER"],
            password=values["DB_PASSWORD"],
            sslmode=os.environ.get("DB_SSLMODE", "require"),
            connect_timeout=15,
            autocommit=True,
        ) as conn:
            db_setup(conn, values["LITELLM_DB_PASSWORD"])
    except psycopg.Error as exc:
        raise GatewayAdminError(f"db-setup: the database refused or failed ({type(exc).__name__}).") from None
    return "db-setup: role litellm and schema litellm are ready"


async def _main(command: str) -> list[str]:
    url = os.environ.get("LLM_GATEWAY_URL", "")
    master = os.environ.get("LLM_GATEWAY_MASTER_KEY", "")
    if not url or not master:
        raise GatewayAdminError("Set LLM_GATEWAY_URL and LLM_GATEWAY_MASTER_KEY.")
    headers = {"Authorization": f"Bearer {master}"}
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=30) as client:
        if command == "bootstrap":
            return await bootstrap(client, consumers_from_env())
        if command == "budget-check":
            return [await budget_check(client)]
        return await spend(client)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    commands = ("bootstrap", "spend", "budget-check", "db-setup")
    if len(args) != 1 or args[0] not in commands:
        print("usage: python -m tripmate.gateway_admin " + "|".join(commands), file=sys.stderr)
        return 2
    try:
        lines = [_db_setup_from_env()] if args[0] == "db-setup" else asyncio.run(_main(args[0]))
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
