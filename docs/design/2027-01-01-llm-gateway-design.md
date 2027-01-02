# Design: an LLM gateway in front of Bedrock (Plan A)

Date: 2027-01-01. Status: **built 2027-01-01; deployed to AWS (Plan A, test size), tested end to end and destroyed on 2027-01-02** ([results](#tested-on-aws-2-january-2027)). Plan: `docs/design/2027-01-01-llm-gateway-plan.md`. Two changes from this design came out of a security review during the build; they are marked "Changed in the build".

Names used everywhere in this repo: **Plan A** is the ECS Fargate deployment (`deploy/ecs`),
**Plan B** is the Bedrock AgentCore deployment (`deploy/agentcore`). This design changes Plan A
only.

## Why

Today every part of TripMate that talks to a model does it directly with the Anthropic SDK
(`AsyncAnthropicBedrock` in `tripmate/llm.py`). That was the right call for one app and one
provider, but three things are missing once the platform grows:

1. **No token budget.** The per-user quota counts runs (20 a day), not tokens. One run can cost
   200 tokens or 8,000, so runs are the wrong unit for spend.
2. **Consumers share one Bedrock quota with no separation.** The worker and the eval harness use
   the same account quota; a big eval run can starve real users.
3. **Model access is not least-privilege.** Every app task role can call Bedrock directly, and
   model routing and fallback are re-implemented inside each consumer.

An LLM gateway moves model-access policy (which models, how much, who, fallback, spend records)
out of the app into one shared, private service. It is also real experience with a component
that AI platform roles ask for. The design has to make sense on its own merits, not only on a CV.

## Goals

- A LiteLLM proxy runs as a private ECS service in Plan A and is the **only** component allowed
  to call `bedrock:InvokeModel`.
- Two consumers, each with its own virtual key, USD budget and tokens-per-minute limit:
  `tripmate-worker` (the app) and `tripmate-evals` (the eval harness).
- Model aliases `fast` and `smart`; the gateway's router falls back from `smart` to `fast`.
- Spend and token usage recorded per key.
- The app can still run without a gateway: `LLM_BACKEND=bedrock` (default: local runs, Plan B)
  or `LLM_BACKEND=gateway` (Plan A).
- Tests, CI, the Plan A runbook, README and diagrams updated to match.

## Non-goals (v1)

- Other providers (OpenAI, the Anthropic API, self-hosted vLLM). The config format allows adding
  them later; there are no accounts or keys for them now.
- The knowledge-assistant and n8n projects as consumers. They run outside this VPC, and the
  gateway is private; reaching it would need a secured endpoint.
- Redis. With `ha = true` the two gateway tasks count TPM limits separately (approximate). Spend
  budgets are kept in Postgres, so they are shared correctly.
- Moving the guardrail into the gateway. The fail-closed guardrail stays in the app, and the app
  role keeps `bedrock:ApplyGuardrail`.
- Exposing the LiteLLM admin UI anywhere.
- Plan B (AgentCore). It keeps direct Bedrock access. Its runtime uses public networking, so a
  private gateway would force VPC mode and NAT and remove Plan B's near-zero idle cost. The
  contrast is deliberate.

## Anti-goals

- A gateway the app can bypass. No silent direct-Bedrock fallback, or budgets mean nothing.
- The master key or any virtual key in Terraform state, plan output, logs or the repo.
- Any public path to the gateway.

## Constraints

- Plan A: ARM64 Fargate in private subnets, Bedrock through the `bedrock-runtime` VPC endpoint,
  RDS PostgreSQL 17, everything in `deploy/ecs`. Terraform 1.11 or newer, AWS provider ~> 6.75.
- App code stays on the Anthropic SDK and the Messages API (no OpenAI-format client).
- Runbook style unchanged: paste-safe blocks; the owner runs every AWS and Terraform command.
- Cost at test size: one more small task, about USD 0.02 an hour.

## Approaches

| Option | Verdict |
|---|---|
| **Private ECS service inside Plan A** (LiteLLM) | **Chosen.** Same pattern as AWS's "Multi-Provider Generative AI Gateway" guidance (LiteLLM on ECS), minus the internet-facing load balancer, because every consumer is inside the VPC. |
| Local docker compose only | Cheapest, but nothing deployed to show. May be kept as a dev convenience. |
| Also inside Plan B (AgentCore) | Rejected (see Non-goals). |
| Hosted SaaS gateway | Rejected for v1: all prompts through a third party, and less platform work to show. |

## Design

```
worker (ECS) ──virtual key──► litellm.<namespace>:4000 (ECS, private) ──SigV4──► bedrock-runtime endpoint ──► Haiku / Sonnet
eval job (one-off ECS task) ──virtual key──┘        │
                                                    └──► RDS PostgreSQL (schema "litellm"): keys, budgets, spend
```

1. **Service.** Own image in ECR, built `FROM` a pinned LiteLLM release (by digest) with the
   config baked in; ECR scans it on push; the admin UI's sign-in is switched off (LiteLLM 1.110.4
   still serves its static page; the admin API stays, behind the master key, for the bootstrap task). 0.5 vCPU / 1 GB; one task,
   two with `ha = true`. Found through a Cloud Map private DNS name on port 4000. Its security group
   only accepts the worker security group (see Network). It is **not** behind the internal ALB,
   because that ALB is CloudFront's origin.
2. **Keys.** A master key (admin only) and one virtual key per consumer, all generated by
   Terraform as ephemeral values and written to Secrets Manager through write-only arguments, so
   they never reach state. *Changed in the build:* one JSON secret holds them all (and LiteLLM's
   database password); each container receives only its fields. Every consumer key may call only
   `/v1/messages` (`allowed_routes`): no other LiteLLM route, no Bedrock pass-through. After `apply`, a one-off bootstrap task registers the two virtual keys
   with LiteLLM (`/key/generate` with the pre-set key value, budget, TPM and RPM limits). That is
   one extra runbook step.
3. **Models.** `fast` is Haiku 4.5 and `smart` is Sonnet 4.6 (the same cross-region inference
   profiles as today). The router falls back `smart` → `fast`. Retries are bounded end to end:
   the gateway retries at most once and the app SDK once, so a failing call can't fan out. A
   timed-out attempt isn't retried at all, so Sonnet then Haiku (80 s + 80 s) finishes inside the
   worker's 180 s timeout and the app never resends a call the gateway is still working on.
4. **App.** New setting `LLM_BACKEND`. A `GatewayLLM` class uses
   `AsyncAnthropic(base_url=<gateway>, api_key=<virtual key>)` against LiteLLM's Anthropic-format
   `/v1/messages`, with the same `complete` / `complete_tool` contract, so the graph doesn't
   change. Plan A sets `FAST_MODEL=fast` and `SMART_MODEL=smart`. In gateway mode the in-app
   fallback is off (the router owns it). The app still sets `model_fallback_used` by comparing the
   alias it asked for with the model the gateway reports it used. `APP_ENV=prod` refuses gateway
   mode without a URL and a key.
5. **IAM.** The gateway task role gets `bedrock:InvokeModel` on the two profiles and their models.
   The app role loses it and keeps `bedrock:ApplyGuardrail`. The gateway and the one-off tasks
   have their own execution roles, each reading only the secrets its containers use; the one-off
   tasks can't read the database master secret.
6. **Database.** Same RDS instance, separate schema `litellm`. *Changed in the build:* LiteLLM
   connects as its own role, `litellm`, which can create tables in schema `litellm` and cannot read
   the app's tables. An init container in the gateway's task (`db-init`, on the app image) creates
   or refreshes that role with the master credentials, under a Postgres advisory lock so two tasks
   can start together; the gateway container never receives the master credentials. The schema
   belongs to the master user and the role gets `USAGE` and `CREATE` on it, because on RDS the
   master user is not a superuser. The connection uses TLS (`sslmode=require`): RDS PostgreSQL 15+
   refuses plain connections.
7. **Evals.** `evals/` is added to the Plan A image. The eval job is a one-off Fargate task with
   its own task definition (an override can't swap secrets), using the evals key, so its budget is
   separate from the worker's.
8. **Failure behaviour.** If the gateway is down, the worker's model calls fail and the existing
   degrade and mark-failed paths apply. A run the gateway refuses (unknown key, spent budget)
   fails with that reason and raises the `llm-access-denied` CloudWatch alarm. ECS replaces the task; with `ha = true` there are two
   tasks in two AZs.
9. **Security, in layers.** Private network (one layer only) + a revocable key per consumer +
   budgets and TPM limits that cap the blast radius + only the gateway's role can invoke models +
   the master key only in Secrets Manager and the bootstrap task + a pinned, scanned image.

## Network

Diagram: `cloud/out/tripmate-01-full.png` (tab 1, "Plan A (ECS Fargate)", in `TRIPMATE-ARCHITECTURE.html`).

Plan A's VPC (`10.20.0.0/16`) spans two AZs. Public subnets hold only the NAT gateway. Private
subnets hold the internal ALB, the API, worker and gateway tasks, RDS, and the Bedrock interface
endpoint. There are two ways in, and they are kept apart on purpose:

1. **User traffic (north-south).** Browser → CloudFront (+ WAF) → CloudFront VPC origin →
   internal ALB → API tasks. The ALB has no public address; its security group admits only
   CloudFront's origin-facing address range.
2. **Service-to-service (east-west).** Worker → gateway. The worker resolves a private Cloud Map
   DNS name (`litellm.<namespace>`, port 4000) straight to the gateway tasks. *Changed in the
   build:* the gateway's security group admits only a `worker` security group (the worker, the eval
   job and the gateway admin task), not the `app` group the internet-facing API tasks use.

Why the gateway is not behind the ALB: the ALB is CloudFront's origin, the door for the public.
Anything routed through it is one CloudFront setting away from being reachable from the
internet, and its security group admits CloudFront, not just our tasks. Keeping the gateway off
the ALB means there is no path from the internet to it at all, and service-to-service calls skip
a hop they don't need.

| Security group | Accepts | From |
|---|---|---|
| `alb` | 80 | CloudFront origin-facing prefix list only |
| `app` (API tasks) | 8000 | `alb` |
| `worker` (worker, eval job, gateway admin) | none | (outbound only) |
| `gateway` | 4000 | `worker` only |
| `db` | 5432 | `app`, `worker`, `gateway` |
| `endpoints` (Bedrock) | 443 | `worker` (ApplyGuardrail), `gateway` (InvokeModel) |

Outbound: the gateway reaches Bedrock through the interface endpoint and Postgres directly; the
worker reaches the tool APIs (Tavily, AviationStack, OpenWeatherMap) through the NAT gateway.

## Spike first (throwaway, local, no AWS calls)

Run LiteLLM locally in Docker with Bedrock pointed at a local mock endpoint and dummy
credentials. Send the app's real forced-tool request (`ROUTE_TOOL`) through the Anthropic SDK to
`/v1/messages` and check:

1. the request that leaves for "Bedrock" still forces the tool (`tool_choice`);
2. the `tool_use` reply comes back in Anthropic shape, with token usage;
3. which response field or header names the model that actually answered (for fallback reporting).

If any of these fails, the fallback route is LiteLLM's Bedrock pass-through. The spike decides
which route the build uses.

## Spike result (2027-01-01, local, no AWS calls)

LiteLLM 1.110.4 (`litellm-database:main-stable`, digest
`sha256:d8cd8c5b8bde7e3959b22f5adbd5492d5a12be143173ebb1c7a4f30d07028005`) with a mock Bedrock
endpoint and fake credentials.

- **Route: `/v1/messages`.** The forced tool survives. The gateway called Bedrock
  `InvokeModel` (`/model/us.anthropic.claude-sonnet-4-6/invoke`) with the Anthropic body
  unchanged, including `tool_choice: {"type": "tool", "name": "route_request"}`. The SDK got a
  `tool_use` block, `stop_reason: tool_use` and usage. No pass-through route needed.
- **Who answered: response headers, not the body.** `x-litellm-model-group` names the alias that
  answered (`smart`, or `fast` after a fallback), `x-litellm-model-name` the model
  (`bedrock/<model id>`), `x-litellm-attempted-fallbacks` the count. On a fallback the body's
  `model` field echoed the upstream reply, so it is not reliable.
- **Errors.** Unknown key: 401 `authentication_error` (`litellm_error_type:
  token_not_found_in_db`). Budget: 422 `invalid_request_error` (`litellm_error_type:
  budget_exceeded`). The gateway's messages include a masked key tail (`sk-...` plus 4
  characters), so the app must never log or re-raise the gateway's text.
- **Budgets** are checked before each call against the spend so far, so one call can overshoot.
  Spend reaches Postgres about once a minute; the live figure is in the
  `x-litellm-key-spend` header.
- **Prices:** the bundled price list (`LITELLM_LOCAL_MODEL_COST_MAP=True`, no internet) already
  prices both profiles (USD 0.0018 for 321 in / 45 out tokens on Sonnet 4.6).
- **Image:** has `linux/arm64`; health at `/health/liveliness` and `/health/readiness`; takes
  `DATABASE_URL`; database migrations run offline under a lock, so two tasks are safe. It runs as
  root by default.
- **Key admin:** `/key/generate` accepts a pre-set key value; a repeated alias returns 400
  "already exists", and `/key/update` with the key then changes budgets. Admin replies echo the
  full key, so they are never logged. `/key/list?return_full_object=true` gives alias and spend.

## Testing

- Unit: `GatewayLLM` against a stubbed HTTP server: request shape, auth header, aliases, fallback
  detection, and 429/5xx mapped to `LLMUnavailable`. Settings validation for gateway mode.
- CI: the existing ruff, mypy, pip-audit, pytest, and `terraform validate` for `deploy/ecs`.
- Live, by the owner, in the Plan A runbook: bootstrap the keys, run one plan end to end, run the
  eval job, read spend per key, then create a throwaway key with a tiny budget and confirm the
  gateway refuses it and the app reports that cleanly.

## Left to the builder

- The LiteLLM version and digest; whether its image has an ARM64 build (if not, this one service
  runs on X86_64 Fargate).
- The health-check path, and how LiteLLM takes its database URL (environment parts or a small
  entrypoint that assembles it).
- Keep the gateway off the internet at startup: LiteLLM fetches its model price list from GitHub
  by default; use the local copy bundled in the image instead.
- Bedrock prices for the two profiles in LiteLLM's cost map. If they are missing, set per-token
  costs in the config, or budgets won't count.
- Budget numbers. Proposal for the test stack: worker USD 5 a day and 200k TPM; evals USD 3 a day
  and 100k TPM.

## Tested on AWS (2 January 2027)

Plan A at test size (one NAT, single-AZ RDS, one task per service), from `main` at `eee5e85`,
following `deploy/ecs/RUNBOOK.md`; destroyed the same day.

- The first apply (1 January) stopped at 79 of 100 resources: EC2 rejected an apostrophe in the
  ALB security group's description, which `terraform validate` doesn't check. It was fixed, with
  a test over every security group description (`tests/test_aws_limits.py`), and the stack was
  rebuilt.
- After the apply: gateway, API and worker stable (1/1). The gateway task runs `db-init` on the
  app image and LiteLLM on the gateway image, and connects as `litellm`. The worker role's only
  actions are `bedrock:ApplyGuardrail` and four SQS ones.
- Bootstrap: exit code 0, both consumers created.
- A plan through the gateway ("Plan 3 days in Tokyo with a nice hotel"): every model call,
  `POST /v1/messages` to `litellm.<name>.internal:4000`, returned 200. The first step made 4
  calls in 22.8 s (4,856 input and 1,727 output tokens); the draft was approved and the run
  completed with five sources.
- Guardrail: an off-topic request was blocked in 0.93 s with one model call.
- Second consumer: the eval job, on its own key, ran the routing suite (3 cases, exact match 1.0,
  p50 1.22 s, p95 2.32 s, estimated USD 0.00582).
- Budget: a throwaway key's second call was refused with `budget_exceeded`.
- Spend: `tripmate-worker` USD 0.0811 of 5.00 a day and `tripmate-evals` USD 0.0058 of 3.00.
  The gateway's figure for the eval job matches the app's own estimate.
- Not exercised on AWS: the Sonnet-to-Haiku fallback and the TPM limits. The local spike and the
  tests cover both.

## Known limits (accepted for v1)

- **No TLS on the worker → gateway hop.** It stays inside the VPC, behind a security-group
  allowlist and per-consumer keys, but prompts and virtual keys cross it unencrypted. Real TLS
  needs a private CA: ECS Service Connect with TLS, or an internal NLB with a certificate.
- **Budgets can be overshot by one call:** the check runs before a call, against the spend so far.
- **Spend is about a minute behind** in Postgres (`spend`); the live figure is in a response header.
- **TPM limits are per gateway task** (no Redis): with `ha = true` each of the two tasks counts on
  its own. Spend budgets are shared correctly.
- **Key rotation is a procedure, not an apply.** All the values are rewritten whenever
  `gateway_keys_version` changes, and ECS reads secrets only when a task starts: keep the version
  in `gateway.auto.tfvars` (never `-var`), restart the gateway, run the bootstrap, restart the
  worker (RUNBOOK, "Rotating the gateway's keys"). Rotating one consumer's key rotates them all.
- **A rejected key or a spent budget fails the run** with that reason (`LLMKeyRejected`,
  `LLMBudgetExhausted`): never retried, never answered by the fallback model, never a stand-in.

## What the CV may say, and when

Only after it is deployed and tested, and in these words or narrower: *"Self-hosted LLM gateway
(LiteLLM on ECS Fargate, private) in front of Amazon Bedrock: per-consumer virtual keys with USD
budgets and TPM limits, Sonnet→Haiku fallback in the gateway, spend tracking per key; app roles
lost direct model access, and the gateway runs on its own least-privilege database role."*
