"""Every setting TripMate reads, validated once at startup.

A bad setting should fail the deploy, not a user's request at 2 a.m. So the
app builds ``Settings`` when it starts, and any missing or contradictory value
stops it with a readable error (``pydantic-settings``).

Values come from environment variables, then from a local ``.env`` file. The
deployment templates set environment variables; ``.env`` is for local runs.
"""

from __future__ import annotations

import functools
import os
import re
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_FAST_MODEL = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
DEFAULT_SMART_MODEL = "us.anthropic.claude-sonnet-4-6"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", populate_by_name=True)

    # ---- Where and how it runs ----
    app_env: Literal["local", "dev", "prod"] = "local"
    # TRIPMATE_AWS_REGION first: the deploy templates set it, so they never
    # have to touch a variable name the platform may reserve.
    aws_region: str = Field(
        default="us-east-1",
        validation_alias=AliasChoices("TRIPMATE_AWS_REGION", "AWS_REGION", "AWS_DEFAULT_REGION"),
    )

    # ---- Models (Claude on Amazon Bedrock) ----
    fast_model: str = Field(DEFAULT_FAST_MODEL, validation_alias="TRIPMATE_FAST_MODEL")
    smart_model: str = Field(DEFAULT_SMART_MODEL, validation_alias="TRIPMATE_SMART_MODEL")
    llm_timeout_s: float = Field(90.0, gt=0, le=600)
    llm_max_retries: int = Field(3, ge=0, le=8)
    # Plan A: the worker and the eval job reach Claude through the private
    # LiteLLM gateway (aliases "fast"/"smart", a virtual key per consumer).
    # Not GATEWAY_URL: that is Plan B's AgentCore gateway for the tools.
    llm_backend: Literal["bedrock", "gateway"] = "bedrock"
    llm_gateway_url: str = ""
    llm_gateway_key: SecretStr | None = None

    # ---- Guardrails ----
    bedrock_guardrail_id: str = ""
    bedrock_guardrail_version: str = "DRAFT"
    max_input_chars: int = Field(2000, ge=100, le=10_000, validation_alias="TRIPMATE_MAX_INPUT_CHARS")

    # ---- Checkpointer: where paused runs are saved ----
    checkpointer: Literal["memory", "postgres", "agentcore"] = "memory"
    database_url: SecretStr | None = None
    db_host: str = ""
    db_port: int = 5432
    db_name: str = "tripmate"
    db_user: str = ""
    db_password: SecretStr | None = None
    db_sslmode: Literal["disable", "require", "verify-ca", "verify-full"] = "require"
    db_pool_max: int = Field(10, ge=1, le=100)
    agentcore_memory_id: str = ""

    # ---- Runs: the register of who started what, and its status ----
    run_store: Literal["memory", "postgres", "dynamodb"] = "memory"
    runs_table: str = ""
    executor: Literal["inline", "sqs"] = "inline"
    sqs_queue_url: str = ""

    # ---- Tools ----
    tools_backend: Literal["local", "gateway", "fake"] = "local"
    gateway_url: str = ""
    tool_timeout_s: float = Field(20.0, gt=0, le=120)
    tavily_api_key: SecretStr | None = None
    aviation_stack_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("AVIATION_STACK_API_KEY", "AVIATIONSTACK_API_KEY")
    )
    openweather_api_key: SecretStr | None = None

    # ---- Sign-in ----
    auth_mode: Literal["dev", "cognito"] = "dev"
    cognito_user_pool_id: str = ""
    cognito_client_id: str = ""
    cognito_domain: str = ""  # e.g. tripmate-abc123.auth.us-east-1.amazoncognito.com

    # ---- Limits (denial-of-wallet protection) ----
    quota_runs_per_day: int = Field(20, ge=1, le=10_000)
    quota_active_runs: int = Field(2, ge=1, le=100)
    max_concurrent_runs: int = Field(4, ge=1, le=64)

    # ---- Workflow ----
    critic_max_rounds: int = Field(1, ge=0, le=2)

    # ---- Logs ----
    log_format: Literal["json", "text"] = "json"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @model_validator(mode="after")
    def _check_combinations(self) -> Settings:
        problems: list[str] = []

        if self.checkpointer == "postgres" and not (
            self.database_url or (self.db_host and self.db_user and self.db_password)
        ):
            problems.append("CHECKPOINTER=postgres needs DATABASE_URL, or DB_HOST, DB_USER and DB_PASSWORD.")
        if self.run_store == "postgres" and not (
            self.database_url or (self.db_host and self.db_user and self.db_password)
        ):
            problems.append("RUN_STORE=postgres needs DATABASE_URL, or DB_HOST, DB_USER and DB_PASSWORD.")
        if self.checkpointer == "agentcore" and not self.agentcore_memory_id:
            problems.append("CHECKPOINTER=agentcore needs AGENTCORE_MEMORY_ID.")
        if self.run_store == "dynamodb" and not self.runs_table:
            problems.append("RUN_STORE=dynamodb needs RUNS_TABLE.")
        if self.executor == "sqs" and not self.sqs_queue_url:
            problems.append("EXECUTOR=sqs needs SQS_QUEUE_URL.")
        if self.llm_backend == "gateway":
            if not self.llm_gateway_url.startswith(("http://", "https://")):
                problems.append("LLM_BACKEND=gateway needs LLM_GATEWAY_URL starting with http:// or https://.")
            if self.llm_gateway_key is None or not self.llm_gateway_key.get_secret_value():
                problems.append("LLM_BACKEND=gateway needs LLM_GATEWAY_KEY (this consumer's virtual key).")
        if self.tools_backend == "gateway" and not self.gateway_url.startswith("https://"):
            problems.append("TOOLS_BACKEND=gateway needs GATEWAY_URL starting with https://.")
        if self.auth_mode == "cognito" and not (self.cognito_user_pool_id and self.cognito_client_id):
            problems.append("AUTH_MODE=cognito needs COGNITO_USER_POOL_ID and COGNITO_CLIENT_ID.")
        if self.bedrock_guardrail_id and not _valid_guardrail_version(self.bedrock_guardrail_version):
            problems.append("BEDROCK_GUARDRAIL_VERSION must be DRAFT or a version number.")

        if self.app_env == "prod":
            # Production must not quietly fall back to the developer defaults.
            if self.auth_mode != "cognito":
                problems.append("APP_ENV=prod needs AUTH_MODE=cognito (dev sign-in is local only).")
            if self.checkpointer == "memory":
                problems.append("APP_ENV=prod needs a durable CHECKPOINTER (postgres or agentcore).")
            if self.run_store == "memory":
                problems.append("APP_ENV=prod needs a durable RUN_STORE (postgres or dynamodb).")
            if self.tools_backend == "fake":
                problems.append("APP_ENV=prod can't use TOOLS_BACKEND=fake.")
            if not self.bedrock_guardrail_id:
                problems.append("APP_ENV=prod needs BEDROCK_GUARDRAIL_ID (the managed guardrail layer).")
            elif self.bedrock_guardrail_version.upper() == "DRAFT":
                # DRAFT changes whenever someone edits the guardrail in the
                # console; production pins a numbered, immutable version.
                problems.append("APP_ENV=prod needs a pinned BEDROCK_GUARDRAIL_VERSION, not DRAFT.")

        if problems:
            raise ValueError("Invalid TripMate settings:\n- " + "\n- ".join(problems))
        return self

    def postgres_conninfo(self) -> str:
        """libpq connection string, built from DATABASE_URL or the DB_* parts.

        Built with ``make_conninfo`` so a generated password with special
        characters needs no URL escaping.
        """
        from psycopg.conninfo import make_conninfo

        if self.database_url:
            url = self.database_url.get_secret_value()
            return url if "sslmode=" in url else make_conninfo(url, sslmode=self.db_sslmode)
        password = self.db_password.get_secret_value() if self.db_password else ""
        return make_conninfo(
            host=self.db_host,
            port=self.db_port,
            dbname=self.db_name,
            user=self.db_user,
            password=password,
            sslmode=self.db_sslmode,
            connect_timeout=10,
        )

    @property
    def cognito_issuer(self) -> str:
        return f"https://cognito-idp.{self.aws_region}.amazonaws.com/{self.cognito_user_pool_id}"


def _valid_guardrail_version(version: str) -> bool:
    return version.upper() == "DRAFT" or bool(re.fullmatch(r"[1-9][0-9]{0,7}", version))


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """The process-wide settings. Tests call ``get_settings.cache_clear()``.

    ``TRIPMATE_ENV_FILE`` points at another env file; set it to an empty value
    to read environment variables only (the tests do this).
    """
    env_file = os.environ.get("TRIPMATE_ENV_FILE", ".env") or None
    return Settings(_env_file=env_file)  # type: ignore[call-arg]
