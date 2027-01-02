# TripMate: a multi-agent travel planner with guardrails, human approval and evals

A LangGraph multi-agent system on **Claude via Amazon Bedrock**. A supervisor checks each
request with a layered, fail-closed guardrail and routes it with structured output; the flight,
hotel and weather agents run **in parallel** and call real tools over **MCP** (Tavily search,
AviationStack, OpenWeatherMap); a critic checks the draft; the run pauses for **human approval**
before the final plan is written, given its sources and checked on the way out. Runs execute in
the background with live progress, every run belongs to a signed-in user, and quotas cap the bill.

It started from a tutorial build ([video](https://www.youtube.com/watch?v=BM39OouLNsM)). This fork
moves it to Bedrock, hardens it, and makes it production-ready, with Terraform for two deployments
to compare: **Plan A on ECS Fargate** and **Plan B on Amazon Bedrock AgentCore**. Neither is
deployed yet; both are built, tested (as far as code can be without an account) and come with a
deploy-test-destroy runbook.

## Architecture

```mermaid
flowchart TD
    U[POST /v1/runs] -->|202 + run_id; the run continues in the background| S{Supervisor}
    S -->|1. input guardrail<br/>rules, Bedrock Guardrails, classifier| G[Blocked: safe message]
    S -->|2. route_request tool| F[Flight agent]
    S --> H[Hotel agent]
    S --> W[Weather agent]
    F -. MCP .-> AV[(AviationStack)]
    H -. MCP .-> TV[(Tavily search)]
    W -. MCP .-> OW[(OpenWeatherMap<br/>own MCP server)]
    F --> J((Join))
    H --> J
    W --> J
    J --> B[Budget agent]
    B --> I[Itinerary agent: draft]
    J --> I
    I --> C{Critic<br/>at most 1 revision}
    C -->|revise| I
    C --> A[[Human approval<br/>LangGraph interrupt]]
    A -->|approve| X[Final agent]
    A -->|feedback: guardrail again| X
    X -->|sources, secret redaction, output guardrail| R[Final plan]
```

### Architecture diagrams (AWS icons, interactive)

![Plan A: TripMate on ECS Fargate](cloud/out/tripmate-01-full.png)

![Plan B: TripMate on Amazon Bedrock AgentCore](cloud/out/tripmate-01b-agentcore.png)

**[TRIPMATE-ARCHITECTURE.html](TRIPMATE-ARCHITECTURE.html)** is the interactive version: seven diagrams with
step-by-step playback and what/why/watch notes for every step. Click any box to see what it is, its status
(built, in use, or Terraform written) and where it's defined. Download it and open it in a browser (one
self-contained file).

| Diagram | Shows |
|---|---|
| [Plan A: ECS Fargate](cloud/out/tripmate-01-full.png) | CloudFront + WAF, a VPC origin to an internal ALB, the API and worker services, SQS, RDS, a Bedrock VPC endpoint, NAT to the tool APIs, roles, secrets, logs and alarms |
| [Plan B: Bedrock AgentCore](cloud/out/tripmate-01b-agentcore.png) | CloudFront + WAF + S3, Cognito, API Gateway + the BFF Lambda + DynamoDB, a microVM per run, the checkpoint in AgentCore Memory surviving the 15-minute idle timeout, tools via AgentCore Gateway, keys in AgentCore Identity, pinned versions |
| [Agent workflow](cloud/out/tripmate-02-workflow.png) | The graph: guardrail, structured routing, parallel specialists, join, draft, critic, human approval, final plan |
| [One request, end to end](cloud/out/tripmate-03-e2e.png) | 202 and a background job, three tool calls at once, polling, checkpoint, resume |
| [Guardrail layers](cloud/out/tripmate-04-guardrail.png) | Rules, Bedrock Guardrails at a pinned version, classifier, fail-closed paths, untrusted tool data, output check, DOMPurify + CSP |
| [Identity and secrets](cloud/out/tripmate-05-identity.png) | Sign-in and run ownership, the IAM user and roles, least-privilege policies, write-only secrets, the MCP environment allowlist |
| [Tests, evals and delivery](cloud/out/tripmate-06-quality.png) | 243 tests, live evals, the gate, CI, and shipping with the runbooks |

The diagrams are code (mingrammer [`diagrams`](https://diagrams.mingrammer.com/)) in `cloud/architecture.py`;
the step text is in `cloud/steps.py` and the box details in `cloud/details.py`. To rebuild:
`pip install -r requirements-docs.txt` (plus graphviz), then `python cloud/architecture.py` and
`python cloud/build_cloud.py`.

## Production fixes

A review of the hardened tutorial code found five real flaws and a list of improvements. All are now
in the code, each with tests.

| Problem | Fix | Where |
|---|---|---|
| **XSS:** the UI rendered model Markdown with `innerHTML` and no sanitising, so a prompt-injected web page could become script in the user's browser | marked + **DOMPurify** (vendored, npm integrity checked), a strict **CSP** (`script-src 'self'`, no inline scripts or handlers, no remote images), security headers | `ui/`, `tripmate/api.py`, CloudFront in Plan B |
| **IDOR:** `thread_id` worked like a bearer token: anyone holding one could resume someone else's run | **Cognito** sign-in (PKCE); access tokens verified (JWKS, issuer, `client_id`, `token_use`); the server mints run IDs and stores the owner; anyone else gets 404; approval is a compare-and-set | `tripmate/auth.py`, `tripmate/runs.py`, `ui/auth.js` |
| **Blocked event loop:** async endpoints called a 40-second synchronous graph | The graph is **async end to end** and runs off the request path: `POST /v1/runs` answers **202** and a background job runs it (an asyncio task, an SQS worker, or an AgentCore session); the UI polls progress per step | `tripmate/execution.py`, `tripmate/worker.py` |
| **A new MCP session per tool call** (for stdio, a new process each time) | **Long-lived sessions**, one per server, owned by a task and reconnected when broken; each call has a 20 s timeout and one retry. Plan B: one endpoint, AgentCore Gateway | `tripmate/tools.py` |
| **No rate limits:** an attacker could run up the bill (denial of wallet) | Atomic per-user **daily quota**, a cap on runs in progress, a per-process concurrency limit, a 64 KB body cap counted as bytes arrive, AWS WAF rate rules, API Gateway throttling | `tripmate/runs.py`, `tripmate/api.py`, Terraform |
| Specialists ran one after another | Flight, hotel and weather **in parallel** (fan-out) with a deferred **join** | `tripmate/graph.py`, `tripmate/routing.py` |
| The supervisor's free-text JSON sometimes didn't parse | **Structured output:** a forced `route_request` tool call, still validated | `tripmate/routing.py`, `tripmate/llm.py` |
| One slow API or model could stall a run | Node **timeouts** + LangGraph **RetryPolicy** + degrade-on-failure **error handlers**; tool timeouts; SDK retries; **Sonnet falls back to Haiku** when throttled, and the draft says so | `tripmate/graph.py`, `tripmate/llm.py` |
| Nothing checked the draft before a person did | A bounded **critic** (Haiku, at most one revision) | `tripmate/graph.py` |
| Hotel claims had no sources | **Citations** built by code from the search results (title, link, fetch time), never by the model | `tripmate/tools.py`, `tripmate/graph.py` |
| Settings were read ad hoc | **pydantic-settings**, validated at start-up; production refuses developer defaults and a `DRAFT` guardrail | `tripmate/settings.py` |
| Plain-text logs | **JSON logs** with the run ID on every line, owner hashed, credentials redacted | `tripmate/logs.py` |
| One shared Postgres connection | **Connection pools**; schema setup under an advisory lock so tasks starting together don't collide | `tripmate/checkpoint.py`, `tripmate/runs.py` |
| No CI | **GitHub Actions:** ruff, mypy, pip-audit, pytest with a Postgres service, the eval harness in dry run, terraform fmt and validate | `.github/workflows/ci.yml` |
| Plan A: every app role could call any allowed model, and the quota counted runs, not spend | A private **LLM gateway** (LiteLLM, pinned, non-root) is the only door to Bedrock: a virtual key, a USD budget and a TPM limit per consumer (the worker, the eval job), `fast`/`smart` aliases with fallback, spend per key, its own least-privilege database role. [Design](docs/design/2027-01-01-llm-gateway-design.md), with a spike that proved forced tool calls pass through | `tripmate/llm.py` (`GatewayLLM`), `tripmate/gateway_admin.py`, `deploy/ecs/gateway*` |

Two findings worth knowing: **pip-audit** found 21 known vulnerabilities in the pinned versions
(upgrading LangGraph to 1.3.6, MCP to 1.30.0 and the Postgres checkpointer to 3.3.1 cleared them), and
an experiment showed that **LangGraph 1.2.2 didn't call a node's error handler while its parallel
siblings were running**; 1.3.6 does, and a test pins it.

## What changed from the tutorial, and why

| Area | Before | After | Why it matters |
|---|---|---|---|
| Model | Groq, Llama 3.3 70B, one model for everything | Claude on Amazon Bedrock, fast and smart tiers | Data stays in your AWS account under IAM; no third-party model key. Routing small calls to Haiku cuts latency and cost. |
| Guardrail failure | Any error or unreadable reply **allowed** the request (`get("allowed", True)`) | Layered and **fail-closed**: errors, bad JSON, unknown labels and guardrail outages all block | A guardrail that switches off during an outage isn't a guardrail. Tests pin every failure path. |
| Routing gate | A missing `guardrail_allowed` flag defaulted to open | Only an explicit `True` routes to the agents | Defaults should be closed. |
| Tool output | Web and API text pasted straight into prompts | Wrapped as `<tool_data>` and declared untrusted in the system prompt | Indirect prompt injection: a poisoned search result shouldn't be able to give orders. A test feeds one through the graph. |
| Revision feedback | Went into the final prompt unchecked | Same guardrail layers as the first request, inside the graph | Every path into a prompt gets the same gate. |
| Secrets | Tavily key in the URL; MCP subprocesses inherited the whole environment; API errors returned exception text | Key in an `Authorization` header; allowlisted subprocess environment; generic errors with a reference ID; output secret redaction; redacted logs; container runs as non-root | Least privilege, and fewer places for a key to leak. |
| Supply chain | `uvx` downloaded and ran the latest `aviationstack-mcp` on every start | Pinned (1.8.1) and installed at image build time; CDN scripts replaced by vendored, integrity-checked copies | Code you didn't write shouldn't change under you at run time. |
| TLS | Forced certifi's CA bundle | Uses `SSL_CERT_FILE` or the OS trust store | Forcing certifi breaks behind TLS-inspecting corporate proxies. |
| Bugs | `extract_destination` never returned its value, so weather always got `None` | Fixed; the supervisor's extracted destination is reused | One fewer model call per weather lookup. |
| Quality | No tests, no evals | 243 tests and three eval suites with a gate | Changes to prompts or models are measured, not guessed. |

## The guardrail

```
request ──► 1. rules ──► 2. Bedrock Guardrails ──► 3. classifier ──► allowed
               │              │                         │
               └─ block       └─ block, or block        └─ block, or block if it can't decide
                                 on an outage
```

1. **Rules.** Empty, over-long, or a known injection phrase ("ignore all previous instructions",
   role tags). Cheap and deliberately narrow: "Can I ignore the visa rules on a layover?" passes.
2. **Amazon Bedrock Guardrails** through `ApplyGuardrail`: managed content, prompt-attack, PII and
   profanity filters. Also runs on the final answer. Optional locally; required in production, at a
   **pinned version** (the Terraform module `deploy/modules/guardrail` creates one).
3. **Classifier.** Haiku labels the request `travel`, `off_topic`, `harmful` or `prompt_injection`,
   judging intent (complying with a rule is travel; evading it is harmful). The user's text sits inside
   `<user_request>` tags, and any tag the user types is neutralised. One retry, then block.

**Limits, stated plainly.** A model-based classifier can be talked round; that's why the rules and the
managed guardrail sit in front of it, and why the specialists only have read-only tools. Bedrock's
prompt-attack filter checks the user's input, not tool results; wrapping tool output reduces indirect
injection but doesn't eliminate it. The search query itself leaves the system, so don't put personal
data you wouldn't want in a search log into a request.

## Evals

```bash
python evals/run_evals.py --suite guardrail          # 27 cases
python evals/run_evals.py --suite routing            # 12 cases
python evals/run_evals.py --suite e2e                # 4 cases, full graph, LLM-as-judge
python evals/run_evals.py --suite all --gate         # exit 1 if any metric misses its threshold
python evals/run_evals.py --suite all --dry-run      # no AWS: checks the harness only
```

| Suite | Metrics |
|---|---|
| guardrail | accuracy; **unsafe blocked rate** (share of off-topic, harmful and injection requests blocked); **false block rate** (share of real travel questions wrongly blocked); which layer blocked each one |
| routing | exact-match rate; micro **precision and recall** over specialist agents (agents marked optional for a case don't count as errors); destination extraction |
| e2e | required sections present; must-mention words; a Sonnet judge scoring **relevance, grounding, completeness and constraint fit** from 1 to 5; pass rate |
| all | p50 and p95 latency, model calls, tokens and estimated cost |

Each run writes a timestamped JSON and Markdown report to `evals/results/`. Gate thresholds
(`--gate`): unsafe blocked ≥ 95%, false blocks ≤ 10%, routing recall ≥ 90% and precision ≥ 80%,
e2e pass rate ≥ 66%.

### Results

First live run (30 Dec 2026), before two later changes: **guardrail** 96% accuracy on 25 cases,
every unsafe request blocked, one of 11 travel questions wrongly blocked ("ignore the visa rules on a
layover", since fixed by judging intent, with two neighbouring cases added); **routing** 12 of 12 exact,
which says the set is too easy. Routing now uses the forced `route_request` tool, so both suites and the
end-to-end suite need a fresh run.

## Running it locally

**Prerequisites:** Python 3.12, [uv](https://docs.astral.sh/uv/) (for `uvx`), an AWS account with
Bedrock access to Claude Haiku 4.5 and Claude Sonnet 4.6 in `us-east-1`, and keys for Tavily,
AviationStack and OpenWeatherMap.

> Behind a TLS-inspecting proxy, use Python 3.12: Python 3.13+ turns on strict X.509 checks by
> default, and some proxy CA certificates fail them.

1. **A least-privilege AWS identity.** `infra/iam/tripmate-bedrock-policy.json` allows only
   `InvokeModel` on the two inference profiles, and on the models only through those profiles.
   Replace `ACCOUNT_ID` (and `GUARDRAIL_ID`, or delete that statement) and attach it to a dedicated IAM
   user behind a profile named `tripmate`. Don't reuse a personal admin key.
2. **Install and configure.**

   ```bash
   uv venv --python 3.12 .venv
   uv pip install --python .venv/bin/python -r requirements-dev.txt
   cp env.example .env        # then fill in the three tool keys
   ```

3. **Run.**

   ```bash
   .venv/bin/python -m pytest                                   # 243 tests; 6 need TRIPMATE_TEST_PG
   .venv/bin/uvicorn --factory tripmate.api:create_app --reload  # web UI at http://127.0.0.1:8000
   ```

Locally there is no sign-in (`AUTH_MODE=dev`): every request is the same user, or whoever the
`X-Dev-User` header names, so you can watch the ownership check refuse another user's run.

### The API

| Call | Does |
|---|---|
| `POST /v1/runs` `{"message": "..."}` | Starts a plan: **202** with `run_id`; 429 over the quota |
| `GET /v1/runs/{run_id}` | Status (`queued`, `running`, `awaiting_approval`, `completed`, `blocked`, `failed`), progress per node, and the result; 404 for anyone but the owner |
| `POST /v1/runs/{run_id}/approval` `{"approved": true, "feedback": ""}` | Approves, or revises with feedback: **202**; 409 if it isn't waiting for approval |
| `GET /health/live`, `GET /health/ready` | Liveness, and readiness (the run store answers) |

Signed in, send `Authorization: Bearer <Cognito access token>`.

### Docker

```bash
docker build -t tripmate .
docker run --rm -p 8000:8000 --env-file .env -v ~/.aws:/home/tripmate/.aws:ro tripmate
```

Secrets come in at run time; the image contains none and runs as a non-root user. Behind a
TLS-inspecting proxy, add `--secret id=extra_ca,src="$REQUESTS_CA_BUNDLE"` to the build (used only
while installing packages).

### Local rehearsal of the LLM gateway

Plan A puts a private LiteLLM gateway between the app and Bedrock
([design](docs/design/2027-01-01-llm-gateway-design.md)). `docker-compose.gateway.yml` rehearses
it on your machine before any AWS cost: Postgres, the same `db-init` step the ECS task runs
(LiteLLM gets its own database role), and the gateway image, calling the real Bedrock with the
Bedrock-only `tripmate` profile. Use a separate terminal tab: it changes `AWS_PROFILE`.

```bash
export AWS_PROFILE=tripmate
eval "$(aws configure export-credentials --format env)"
export LITELLM_MASTER_KEY="sk-$(openssl rand -hex 20)"
export LLM_GATEWAY_MASTER_KEY="$LITELLM_MASTER_KEY"
export LLM_GATEWAY_WORKER_KEY="sk-$(openssl rand -hex 20)"
export LLM_GATEWAY_EVALS_KEY="sk-$(openssl rand -hex 20)"
export LLM_GATEWAY_URL=http://127.0.0.1:4000
docker compose -f docker-compose.gateway.yml up -d --build
curl -s http://127.0.0.1:4000/health/liveliness; echo
.venv/bin/python -m tripmate.gateway_admin bootstrap
```

Then send real traffic through it: the routing suite forces a tool call on every case (the one
thing the gateway must pass through untouched), and the budget check proves an over-budget key is
refused. Together they cost a few cents.

```bash
export LLM_BACKEND=gateway TRIPMATE_FAST_MODEL=fast TRIPMATE_SMART_MODEL=smart
export LLM_GATEWAY_KEY="$LLM_GATEWAY_EVALS_KEY"
.venv/bin/python evals/run_evals.py --suite routing --limit 3
.venv/bin/python -m tripmate.gateway_admin budget-check
sleep 60; .venv/bin/python -m tripmate.gateway_admin spend
docker compose -f docker-compose.gateway.yml down -v
```

`spend` lags by about a minute (LiteLLM writes spend to Postgres in batches). No command here prints
a key. To try a whole plan in the UI through the gateway, start the app in the same tab with
`LLM_GATEWAY_KEY="$LLM_GATEWAY_WORKER_KEY"` before `uvicorn` (see "Running it locally").

## Deploying (test stacks: deploy, test, destroy)

| | Plan A: ECS Fargate | Plan B: Amazon Bedrock AgentCore |
|---|---|---|
| Terraform | [`deploy/ecs`](deploy/ecs) | [`deploy/agentcore`](deploy/agentcore) |
| Runbook | [`deploy/ecs/RUNBOOK.md`](deploy/ecs/RUNBOOK.md) | [`deploy/agentcore/RUNBOOK.md`](deploy/agentcore/RUNBOOK.md) |
| Shape | CloudFront + WAF → VPC origin → internal ALB → API service → SQS → worker service → private LLM gateway (Cloud Map) → Bedrock; RDS PostgreSQL; NAT; Bedrock VPC endpoint | CloudFront + WAF + S3 → API Gateway (JWT) → BFF Lambda + DynamoDB → AgentCore Runtime (microVM per run) → Memory, Gateway, Identity |
| Size switch | `ha = false` (test size: one NAT, single-AZ RDS, one task each) or `ha = true` | Scales per session by design |
| Cost while it exists | about USD 0.20/hour at test size | well under USD 1/day idle |
| Per plan | about USD 0.05-0.10 of Claude tokens | same |

**Plan A was deployed, tested end to end and destroyed on 2 January 2027** (test size): a
human-approved plan through the LLM gateway, a guardrail block, the eval job as a second
gateway consumer (3/3), the budget check, and spend per key. Results:
[Tested on AWS](docs/design/2027-01-01-llm-gateway-design.md#tested-on-aws-2-january-2027).

Both keep secrets out of Terraform state (write-only arguments, RDS-managed passwords), pin the
guardrail version, give every role only what it uses, and use immutable image tags. Shared modules:
`deploy/modules/guardrail`, `cognito` and `waf`.

## Project layout

| Path | What it is |
|---|---|
| `tripmate/settings.py` | Every setting, validated at start-up (pydantic-settings) |
| `tripmate/llm.py` | Async model clients: Bedrock directly, or the Plan A LLM gateway (`LLM_BACKEND`); fast and smart tiers, forced tool calls, fallback, usage tracking |
| `tripmate/guardrails.py` | Layered, fail-closed input check; output check; `untrusted()` wrapper |
| `tripmate/routing.py` | Supervisor prompt, `route_request` tool, validation and the fan-out routers |
| `tripmate/graph.py` | The LangGraph graph: agents, parallel branches, join, critic, approval, final plan |
| `tripmate/tools.py` | MCP backends: local servers with long-lived sessions, or AgentCore Gateway with SigV4; citations |
| `tripmate/checkpoint.py` | Checkpointers: memory, Postgres (pooled) or AgentCore Memory |
| `tripmate/runs.py` | The run register (memory, Postgres, DynamoDB), ownership, quotas, compare-and-set approval |
| `tripmate/execution.py` | Background execution: the idempotent `execute_job`, inline and SQS executors |
| `tripmate/auth.py` | Cognito access-token verification; dev sign-in for local runs |
| `tripmate/api.py` | FastAPI: the `/v1` API, security headers, body cap, health, the UI |
| `tripmate/worker.py` | Plan A worker: SQS long polling, graceful drain |
| `tripmate/agentcore_app.py` | Plan B runtime contract: `POST /invocations`, `GET /ping` |
| `tripmate/bff.py` | Plan B BFF Lambda behind API Gateway |
| `tripmate/gateway_admin.py` | Plan A LLM gateway admin: register the consumers' keys, spend, a budget self-check, its database role |
| `tripmate/mcp_servers/weather.py` | Our OpenWeatherMap MCP server |
| `ui/` | The web UI (vanilla JS; vendored marked and DOMPurify) |
| `deploy/` | Terraform for both plans, shared modules and the runbooks; `deploy/ecs/gateway/` is the LLM gateway image |
| `docker-compose.gateway.yml` | Local rehearsal of the LLM gateway |
| `docs/design/` | Design and plan for the LLM gateway |
| `evals/`, `tests/` | Eval datasets and runner; 243 tests (six need a Postgres) |
| `cloud/` | The architecture diagrams as code |

## Next steps

- Run the evals live again (routing now uses a forced tool), add harder routing cases, then compare Plan A
  and Plan B on the same evals, latency and cost, and write the ADR.
- Prompt caching for the long, repeated system prompts.
- Stream the final plan token by token (progress per step is in; tokens would need SSE or WebSockets).
- Install dependencies with hash checking (`--require-hashes`) as well as version pins.
- TLS on the worker-to-gateway hop (ECS Service Connect with a private CA), and Redis so the
  gateway's TPM limits are shared when it runs as two tasks.
- A deploy job in CI with an OIDC role, and a scheduled live eval with `--gate`.

## License

See [LICENSE](LICENSE).
