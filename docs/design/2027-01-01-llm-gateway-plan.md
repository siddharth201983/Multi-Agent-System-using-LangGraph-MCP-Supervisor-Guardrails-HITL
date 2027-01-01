# LLM gateway for Plan A: implementation plan

> For the builder: execute task by task; every step is a checkbox. The owner runs every AWS,
> Terraform and image-push command; the builder runs only local code, tests and local Docker.

**Goal:** Plan A (ECS Fargate) gets a private LiteLLM gateway as its only door to Bedrock, and
the whole thing deploys once, end to end.

**Architecture:** The worker and a one-off eval job call LiteLLM by a private Cloud Map name with
their own virtual keys. LiteLLM holds the `bedrock:InvokeModel` permission, the `fast`/`smart`
aliases, the fallback, the USD budgets, the TPM limits and spend records (in a `litellm` schema on
Plan A's RDS). The app gains a `GatewayLLM` client behind the same interface as `BedrockLLM`.

**Tech stack:** Python 3.12, Anthropic SDK (`AsyncAnthropic`), LiteLLM proxy (pinned image),
Terraform (aws ~> 6.75, random ~> 3.7), ECS Fargate, Cloud Map, Secrets Manager, RDS PostgreSQL 17.

**Spec:** `docs/design/2027-01-01-llm-gateway-design.md` (approved 2027-01-01).

## Global constraints

- One Plan A only: the network + gateway design. The old one-page Plan A tab is replaced.
- Setting names: `LLM_BACKEND` (`bedrock` default | `gateway`), `LLM_GATEWAY_URL`,
  `LLM_GATEWAY_KEY`. They must not reuse `GATEWAY_URL`, which is Plan B's AgentCore tools gateway.
- App code stays on the Anthropic SDK; no OpenAI-format client anywhere in `tripmate/`.
- Plan B is untouched: nothing under `deploy/agentcore` changes, and the default backend stays
  `bedrock`.
- No key in Terraform state, plan output, logs or the repo: ephemeral values plus write-only
  arguments; `gateway_admin` never prints a key.
- Aliases map exactly to today's defaults: `fast` = `us.anthropic.claude-haiku-4-5-20251001-v1:0`,
  `smart` = `us.anthropic.claude-sonnet-4-6`.
- Proposed budgets (test stack): worker USD 5/day, 200k TPM, 60 RPM; evals USD 3/day, 100k TPM,
  30 RPM.
- LiteLLM pinned by digest; ruff, mypy, pip-audit and pytest stay clean; runbook stays paste-safe.
- Public repo: no account IDs, no employer or proxy names.

## Review focus (inputs no happy-path test covers)

1. **Key not registered yet** (bootstrap not run): the gateway answers 401. The run must fail
   with "LLM gateway rejected the key", with no retries and no fallback loop.
2. **Budget exhausted:** the gateway refuses. The run fails with "LLM budget exhausted for this
   consumer". This is not treated as "unavailable", so no Haiku retry (same key, same budget).
3. **RDS password with URL-special characters** (`@ : / ? #`): the database URL must be
   percent-encoded, or LiteLLM can't start.
4. **Forced tool dropped by the gateway:** the supervisor would get prose and silently fall back
   to the full plan. The client must send `tool_choice`, and the spike proves the gateway
   forwards it.
5. **Fallback inside the gateway not reported:** `LLMResult.fallback_from` must be set from the
   gateway's signal, so the UI still shows the fallback note.

---

### Task 1: Spike (throwaway, local, no AWS calls)

**Files:** `$CLAUDE_JOB_DIR/tmp/spike/` only. The result goes into a new "Spike result"
section of the design doc.

- [ ] Start a throwaway Postgres container and the pinned LiteLLM database image. Config: `smart`
      on Bedrock with the runtime endpoint pointed at a local mock server; dummy AWS credentials.
- [ ] The mock records request bodies and returns a canned Anthropic-on-Bedrock `tool_use` reply.
- [ ] Send the real `ROUTE_TOOL` request through `AsyncAnthropic(base_url=<litellm>)` with
      `tool_choice={"type": "tool", "name": "route_request"}`.
- [ ] Record: (a) is the tool still forced in the recorded body; (b) does the SDK get a `tool_use`
      block with usage; (c) which field or header names the model that answered; (d) the exact
      budget-exceeded and bad-key error shapes; (e) ARM64 image availability, the health path, the
      database URL handling, and the offline price-list switch.
- [ ] Decide the route (`/v1/messages` or Bedrock pass-through) and write it down. Stop the
      containers.

### Task 2: One Plan A diagram

**Files:** `cloud/architecture.py`, `cloud/steps.py`, `cloud/details.py`, `cloud/build_cloud.py`,
regenerated `cloud/flows.json`, `cloud/out/*`, `TRIPMATE-ARCHITECTURE.html`.

- [ ] The network + gateway flow becomes tab 1, "Plan A (ECS Fargate)". It absorbs what only the
      old one-page tab had: GitHub Actions → ECR, CloudWatch logs and alarms, the dead-letter
      queue, the 202 + polling path, and the approval resume.
- [ ] Delete the old one-page Plan A flow; keep the file stems of the other tabs.
- [ ] Update the end-to-end and identity tabs for the gateway and its keys.
- [ ] Verify: the build reports no missing details; headless renders of tab 1 (first and last
      step) and tab 2 look right.

### Task 3: App: `GatewayLLM` behind the existing interface

**Files:** modify `tripmate/settings.py`, `tripmate/llm.py`, `tests/test_platform.py`; create
`tests/test_llm_gateway.py`.

**Produces:** `Settings.llm_backend`, `Settings.llm_gateway_url: str`,
`Settings.llm_gateway_key: SecretStr | None`; `class GatewayLLM` with the same `complete` /
`complete_tool` signatures as `BedrockLLM`; `make_llm(settings: Settings | None = None) ->
SupportsComplete`. `get_llm()` uses `make_llm`.

- [ ] Write failing tests. They use `httpx.MockTransport` through `AsyncAnthropic(http_client=...)`,
      so no new dependency:
    - `test_make_llm_defaults_to_bedrock`, `test_make_llm_gateway_mode`
    - `test_gateway_sends_alias_key_and_forced_tool`: path, auth header, `model == "smart"`,
      `tool_choice == {"type": "tool", "name": "route_request"}`
    - `test_gateway_fallback_reported`: the gateway says `fast` answered, so
      `result.fallback_from == "smart"`
    - `test_gateway_429_and_5xx_are_unavailable`, `test_gateway_401_is_clear_error`,
      `test_gateway_budget_exceeded_is_not_unavailable`
    - `test_settings_gateway_requires_url_and_key`
- [ ] Run them, see them fail. Implement. In gateway mode the in-app fallback is skipped (the
      router owns it), and SDK retries are capped at 1.
- [ ] `pytest -q`, `ruff check .`, `mypy` all pass. Commit.

### Task 4: Evals through the gateway; key bootstrap

**Files:** modify `evals/run_evals.py`, `Dockerfile`, `.dockerignore`; create
`tripmate/gateway_admin.py`, `tests/test_gateway_admin.py`.

**Produces:** `python -m tripmate.gateway_admin bootstrap`, and `spend` (prints spend per alias,
never keys). `Consumer(alias: str, key: SecretStr, max_budget_usd: float, tpm_limit: int,
rpm_limit: int)`; `async def bootstrap(client: httpx.AsyncClient, consumers: list[Consumer]) ->
list[str]`.

- [ ] Failing tests: `test_bootstrap_creates_keys` (two `/key/generate` calls with aliases, budgets
      and `budget_duration == "1d"`), `test_bootstrap_updates_existing_key` (an "exists" reply leads
      to `/key/update`), `test_bootstrap_never_logs_keys` (no key value in captured logs).
- [ ] Implement. `run_evals.py` builds both the app LLM and the judge with `make_llm()`. The image
      now includes `evals/`.
- [ ] Tests, ruff and mypy pass. Commit.

### Task 5: Gateway image

**Files:** create `deploy/ecs/gateway/Dockerfile`, `deploy/ecs/gateway/config.yaml`,
`deploy/ecs/gateway/entrypoint.py`, `tests/test_gateway_config.py`.

- [ ] Failing tests: the config has `fast` and `smart` mapped to the two IDs above; a fallback
      `smart → fast`; the master key comes from the environment, not a literal;
      `entrypoint.database_url(...)` percent-encodes `p@ss:w/rd?#` and adds `schema=litellm`.
- [ ] Implement `FROM <pinned digest>`, with the offline price list on. Add per-token prices in the
      config if the spike found the profiles missing from LiteLLM's price list.
- [ ] Local `docker buildx build --platform linux/arm64` (no push) succeeds. Tests pass. Commit.

### Task 6: Terraform

**Files:** create `deploy/ecs/gateway.tf`; modify `deploy/ecs/ecs.tf`, `iam.tf`, `network.tf`,
`variables.tf`, `outputs.tf`.

- [ ] `gateway.tf` adds:
    - an ECR repo for the gateway;
    - the Cloud Map private namespace and service;
    - the `gateway` security group (4000 from `app` only);
    - three secrets (master, worker key, evals key) from ephemeral `random_password` through
      `secret_string_wo` (+ a version variable);
    - the gateway task and execution roles;
    - task definitions for the gateway, bootstrap (app image) and evals (app image);
    - the gateway service (1 task, 2 with `ha`) registered in Cloud Map;
    - a log group.
- [ ] The worker's env gets `LLM_BACKEND=gateway`, `LLM_GATEWAY_URL`, and
      `TRIPMATE_FAST_MODEL=fast` / `TRIPMATE_SMART_MODEL=smart`, plus the worker key as a secret.
      The worker role loses `bedrock:InvokeModel*` and keeps `bedrock:ApplyGuardrail`. The `db` and
      `endpoints` security groups accept `gateway`.
- [ ] Outputs for `run-task`: cluster, private subnets, the app security group, and the bootstrap
      and evals task definitions.
- [ ] Verify: python-hcl2 parses every file and every reference resolves; `terraform fmt -check`
      and `validate` pass in CI after the push.
- [ ] Commit.

### Task 7: Local rehearsal (owner runs it, optional but cheap)

**Files:** create `docker-compose.gateway.yml` and a "Local rehearsal" README section.

- [ ] Compose: Postgres + the gateway image using the owner's Bedrock-only `tripmate` profile
      (read-only mount), with the app started locally in gateway mode. One plan end to end, one
      refused over-budget key. This catches wiring bugs before any AWS cost.

### Task 8: Runbook, docs, final check

**Files:** `deploy/ecs/RUNBOOK.md`, `README.md`, the design doc (status → built), the diagram
statuses.

- [ ] Runbook:
    - build and push two images (app `v1`, gateway `v1`);
    - the plan-review counts (computed from the code);
    - apply, then wait until the gateway is healthy;
    - the bootstrap `run-task`, with exit code 0;
    - the browser test, the eval job, `spend`, and the over-budget check;
    - the cost table;
    - destroy.
- [ ] Full suite, ruff, mypy, pip-audit. Push. CI green. Hand the one-time deploy to the owner.
