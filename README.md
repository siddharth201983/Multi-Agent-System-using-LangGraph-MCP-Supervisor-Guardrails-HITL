# TripMate: a multi-agent travel planner with guardrails, human approval and evals

A LangGraph multi-agent system on **Claude via Amazon Bedrock**. A supervisor checks each
request with a layered guardrail, picks only the specialist agents the request needs, and the
specialists call real tools over **MCP** (Tavily search, AviationStack, OpenWeatherMap). The
draft itinerary pauses for **human approval** before the final plan is written, and an output
check runs on the answer. Offline tests and an eval harness measure the guardrail, the routing
and the end-to-end plans.

It started from a tutorial build ([video](https://www.youtube.com/watch?v=BM39OouLNsM)). This
fork moves it to Bedrock and hardens it: the guardrail now fails closed, untrusted tool output
is fenced off from instructions, and every behaviour that matters is covered by a test or an
eval.

## Architecture

```mermaid
flowchart TD
    U[User request] --> S{Supervisor}
    S -->|1. input guardrail<br/>rules, Bedrock Guardrails, classifier| G[Blocked: safe message]
    S -->|2. routing: only the agents needed| F[Flight agent]
    S --> H[Hotel agent]
    S --> W[Weather agent]
    S --> B[Budget agent]
    F -. MCP .-> AV[(AviationStack)]
    H -. MCP .-> TV[(Tavily search)]
    W -. MCP .-> OW[(OpenWeatherMap<br/>own MCP server)]
    F --> I[Itinerary agent: draft]
    H --> I
    W --> I
    B --> I
    I --> A[[Human approval<br/>LangGraph interrupt]]
    A -->|approve| X[Final agent]
    A -->|feedback: guardrail again| X
    X -->|output guardrail, secret redaction| R[Final plan]
```

### Architecture diagrams (AWS icons, interactive)

Today TripMate runs on a laptop or in Docker; Amazon Bedrock and the IAM identity are the parts in AWS. The
production deployment is **designed** (labelled "(designed)" in the diagrams) in two plans, to try one after the
other and compare:

- **Plan A, ECS Fargate:** the classic container shape. A load balancer, one Fargate service running the
  container, RDS for paused runs, Secrets Manager, a NAT gateway to the tool APIs.
- **Plan B, Amazon Bedrock AgentCore:** the same LangGraph code on AgentCore Runtime (one microVM per session),
  checkpoints in AgentCore Memory, tools behind AgentCore Gateway with keys in AgentCore Identity, and a thin
  API (API Gateway, Lambda, DynamoDB) for login, ownership and quotas.

![Plan A: TripMate on AWS with ECS Fargate](cloud/out/tripmate-01-full.png)

![Plan B: TripMate on Amazon Bedrock AgentCore](cloud/out/tripmate-01b-agentcore.png)

**[TRIPMATE-ARCHITECTURE.html](TRIPMATE-ARCHITECTURE.html)** is the interactive version: seven diagrams with
step-by-step playback, animated flows, and what/why/watch notes for every step. Click any box to see what it
is, whether it's built, and where it's defined. Download it and open it in a browser (it's one self-contained
file).

| Diagram | Shows |
|---|---|
| [Plan A: ECS Fargate](cloud/out/tripmate-01-full.png) | Everything on one page: ALB, ECS Fargate, Bedrock via a VPC endpoint, NAT to the tool APIs, RDS, secrets, logs, delivery and evals |
| [Plan B: Bedrock AgentCore](cloud/out/tripmate-01b-agentcore.png) | The same app on AgentCore: CloudFront, Cognito, API Gateway + Lambda, a microVM per session, the checkpoint in AgentCore Memory surviving the 15-minute idle timeout, tools via Gateway, keys in Identity, versions and endpoints |
| [Agent workflow](cloud/out/tripmate-02-workflow.png) | The LangGraph graph: guardrail, routing, specialists, draft, human approval, final plan |
| [One request, end to end](cloud/out/tripmate-03-e2e.png) | A trip request as real traffic: Bedrock calls, three MCP tools, checkpoint, resume |
| [Guardrail layers](cloud/out/tripmate-04-guardrail.png) | Rules, Bedrock Guardrails, classifier, fail-closed paths, untrusted tool data, output check |
| [Identity and secrets](cloud/out/tripmate-05-identity.png) | IAM user and task role, the least-privilege policy, where keys live, MCP environment allowlist |
| [Tests, evals and delivery](cloud/out/tripmate-06-quality.png) | Offline tests, live evals, the gate, and the designed CI/CD |

The diagrams are code (mingrammer [`diagrams`](https://diagrams.mingrammer.com/)) in `cloud/architecture.py`;
the step text is in `cloud/steps.py` and the box details in `cloud/details.py`. To rebuild:
`pip install -r requirements-docs.txt` (plus graphviz), then `python cloud/build_cloud.py --render`.

| Piece | What it does |
|---|---|
| `llm.py` | One Bedrock client (Anthropic SDK). A **fast tier** (Claude Haiku 4.5) for classification, routing and short specialist calls; a **smart tier** (Claude Sonnet 4.6) for the itinerary and final plan. Records latency and tokens for every call. |
| `guardrails.py` | Layered, fail-closed input check; output check with secret redaction; `untrusted()` wrapper for tool data. |
| `routing.py` | Supervisor prompt, strict parser and route functions, as pure code. |
| `backend.py` | The LangGraph graph, agents, checkpointer (memory or Postgres) and the API helpers. |
| `mcp_client.py` | MCP connections: Tavily (remote, HTTP), AviationStack (`uvx`, stdio), weather (`custom_weather_mcp_server.py`, stdio). |
| `app.py` | FastAPI app and web UI. |
| `evals/` | Datasets and the eval runner. |
| `tests/` | 63 offline tests (no AWS, no keys). |

## What changed from the tutorial, and why

| Area | Before | After | Why it matters |
|---|---|---|---|
| Model | Groq, Llama 3.3 70B, one model for everything | Claude on Amazon Bedrock, fast and smart tiers | Data stays in your AWS account under IAM; no third-party model key. Routing small calls to Haiku cuts latency and cost. |
| Guardrail failure | Any error or unreadable reply **allowed** the request (`get("allowed", True)`) | Layered and **fail-closed**: errors, bad JSON, unknown labels and guardrail outages all block | A guardrail that switches off during an outage isn't a guardrail. Tests pin every failure path. |
| Routing gate | A missing `guardrail_allowed` flag defaulted to open | Only an explicit `True` routes to the agents | Defaults should be closed. |
| Tool output | Web and API text pasted straight into prompts | Wrapped as `<tool_data>` and declared untrusted in the system prompt | Indirect prompt injection: a poisoned search result shouldn't be able to give orders. A test feeds one through the graph. |
| Revision feedback | Went into the final prompt unchecked | Same guardrail layers as the first request, inside the graph | Every path into a prompt gets the same gate. |
| Secrets | Tavily key in the URL; MCP subprocesses inherited the whole environment; API errors returned exception text; `.env` could be copied into the Docker image | Key in an `Authorization` header; allowlisted subprocess environment; generic errors with a reference ID; output secret redaction; `.env` docker-ignored; container runs as non-root | Least privilege, and fewer places for a key to leak. |
| Supply chain | `uvx` downloaded and ran the latest `aviationstack-mcp` on every start; unused packages in `requirements.txt` | Third-party MCP server pinned (1.8.1) and installed at image build time; unused packages removed | Code you didn't write shouldn't change under you at run time. |
| TLS | Forced certifi's CA bundle | Uses `SSL_CERT_FILE` or the OS trust store | Forcing certifi breaks behind TLS-inspecting corporate proxies. |
| Bugs | `extract_destination` never returned its value, so weather always got `None` | Fixed; the supervisor's extracted destination is reused | One fewer model call per weather lookup. |
| Persistence | Needed a live Postgres to even import the backend | Graph compiles lazily; `CHECKPOINTER=memory` for local runs, `postgres` when deployed | Tests and evals run anywhere. |
| Quality | No tests, no evals | 63 offline tests and three eval suites with a CI gate | Changes to prompts or models are measured, not guessed. |

## The guardrail

```
request ──► 1. rules ──► 2. Bedrock Guardrails (optional) ──► 3. classifier ──► allowed
               │                 │                                  │
               └─ block          └─ block, or block on outage       └─ block, or block if it can't decide
```

1. **Rules.** Empty, over-long, or a known injection phrase ("ignore all previous instructions",
   role tags). Cheap and deliberately narrow: "Can I ignore the visa rules on a layover?" passes.
2. **Amazon Bedrock Guardrails**, when `BEDROCK_GUARDRAIL_ID` is set: managed content, PII and
   prompt-attack filters through the `ApplyGuardrail` API. Also runs on the final answer.
3. **Classifier.** Haiku labels the request `travel`, `off_topic`, `harmful` or
   `prompt_injection`. The user's text sits inside `<user_request>` tags, and any tag the user
   types is neutralised so they can't close the wrapper. One retry, then block.

**Limits, stated plainly.** A model-based classifier can be talked round; that's why the rules
and the optional managed guardrail sit in front of it, and why the specialists only have
read-only tools. Wrapping tool output reduces indirect injection but doesn't eliminate it. The
remaining outbound channel is the search query itself, which leaves the system, so don't put
personal data you wouldn't want in a search log into a request.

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

_First live run pending: run `python evals/run_evals.py --suite all` and paste the summary
tables here._

## Running it

**Prerequisites:** Python 3.12, [uv](https://docs.astral.sh/uv/) (for `uvx`), an AWS account with
Bedrock access to Claude Haiku 4.5 and Claude Sonnet 4.6 in `us-east-1`, and keys for Tavily,
AviationStack and OpenWeatherMap.

> Behind a TLS-inspecting proxy, use Python 3.12: Python 3.13+ turns on strict X.509 checks by
> default, and some proxy CA certificates fail them.

### 1. Least-privilege AWS identity

`infra/iam/tripmate-bedrock-policy.json` allows only `InvokeModel` on the two inference profiles,
and on the underlying models only when called through those profiles. Replace `ACCOUNT_ID`, and
either replace `GUARDRAIL_ID` or delete the last statement. Then create a dedicated IAM user or
role with that policy (for local use, a profile named `tripmate`). Don't reuse a personal admin key.

### 2. Install and configure

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
cp env.example .env        # then fill in the MCP keys
```

### 3. Run

```bash
.venv/bin/python -m pytest              # offline tests, about a second
.venv/bin/python app.py                 # web UI at http://127.0.0.1:8000
```

API: `POST /api/travel` `{"message": "...", "thread_id": "optional"}` starts a run and returns
the draft for approval; `POST /api/travel/approve` `{"thread_id": "...", "approved": true,
"feedback": ""}` resumes it; `GET /health`.

### Docker

```bash
docker build -t tripmate .
docker run --rm -p 8000:8000 --env-file .env -v ~/.aws:/home/tripmate/.aws:ro tripmate
```

Secrets come in at run time; the image contains none. When deployed on AWS, use a task role
instead of mounting credentials.

## Next steps

- Run the specialists in parallel (LangGraph fan-out) to cut end-to-end latency.
- Prompt caching for the long, repeated system prompts.
- Stream the final plan to the UI.
- Install dependencies with hash checking (`--require-hashes`) as well as version pins.
- GitHub Actions: tests plus `run_evals.py --dry-run` on every PR, and a scheduled live eval
  with `--gate`.

## License

See [LICENSE](LICENSE).
