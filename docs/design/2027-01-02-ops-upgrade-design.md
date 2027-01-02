# Design: ops upgrade (CI security, CD with OIDC, observability, AIOps, blue/green)

Date: 2027-01-02. Status: **approved 2027-01-02**; one implementation plan per phase. Covers
Plan A (ECS Fargate, `deploy/ecs`) and Plan B (Bedrock AgentCore, `deploy/agentcore`).

## Why

The owner is studying AIOps, GitOps and observability from a reference project
(`devops-ai-playbook/devops-aiops-project`). It runs Node.js microservices on EKS, with GitHub
Actions CI, Argo CD, kube-prometheus-stack and "Kira", a Bedrock Agent that reads logs, metrics
and cluster health. TripMate already does better on tests, evals and secrets handling. It lacks
the rest:
- no CD: Terraform is applied from a laptop;
- no dashboards, custom metrics or traces;
- no AIOps;
- no image, IaC or secret scanning.

This work brings the reference project's ideas into TripMate in forms that fit ECS and AgentCore,
and avoids its anti-patterns:
- static AWS keys in CI;
- plaintext secrets in Git;
- an unauthenticated public Prometheus;
- no probes or resource limits;
- local Terraform state.

## Goals

1. Every push is scanned for secrets (gitleaks), Terraform misconfigurations (Checkov) and image
   vulnerabilities (Trivy). The gates fail the build.
2. Deploys run from GitHub Actions with OIDC, with no long-lived AWS keys.
   - Terraform state lives in S3.
   - Every PR gets a plan comment.
   - Deploy and destroy wait for a manual approval.
3. TripMate emits traces and metrics through OpenTelemetry.
   - CloudWatch gets a dashboard and SLO alarms, defined in Terraform.
   - The same metrics land in Amazon Managed Service for Prometheus (AMP), read by Grafana
     running locally in Docker.
4. An AIOps assistant, **TripMate Ops**, investigates incidents with read-only tools, in two ways:
   - interactively, as an MCP server for Claude Code;
   - automatically, as a Lambda that triages an alarm and emails a root-cause summary.
5. The Plan A API deploys blue/green with ECS's built-in strategy and a smoke-test hook.
6. `ISSUES.md` records the real problems met while building and deploying.
7. One Plan A deploy through the new pipeline tests all of it. Plan B then deploys with the same
   CD, observability and ops support.

## Non-goals

- Kubernetes, Argo CD, kube-prometheus-stack. Pull-based GitOps needs Kubernetes; that belongs to
  the reference project when it is rebuilt on EKS.
- Amazon Managed Grafana. It needs AWS Organizations plus IAM Identity Center, and at least one
  USD 9/month editor licence. Grafana runs locally instead.
- Auto-remediation. TripMate Ops reads and recommends; a person acts.
- Production hardening beyond test stacks: multi-account, production approvals, DR.
- Blue/green on Plan B (AgentCore manages runtime versions itself), or on the worker and gateway
  (no load-balanced traffic to shift).

## Anti-goals (a failure even if everything works)

- Any long-lived AWS access key, in GitHub or anywhere else.
- Secrets in Git, Terraform state, logs, spans, metric labels or TripMate Ops output.
- Prompt or response text in spans or metrics (user data). Only sizes, tokens, models and outcomes.
- TripMate Ops following instructions found inside logs (prompt injection), or holding any write
  permission.
- A PR plan job that can change infrastructure or read secret values.
- High-cardinality metric labels (run IDs, user IDs). IDs go on spans, not metrics.
- Anything left running after a test, or custom metrics beyond a small fixed set.

## Constraints

- The owner's personal AWS account, `us-east-1`. The repo is public: no account IDs, secrets or
  employer wording in it.
- Terraform ≥ 1.10 (S3 native locking); AWS provider 6.x, ≥ 6.4 for ECS blue/green (the repo pins
  `~> 6.75`).
- The owner approves every deploy. Claude never runs Terraform or AWS commands against the account.
- Runbook commands stay paste-safe: no `\` continuations, lines under 100 characters.
- TDD for code, CI green on every PR, one PR per phase.
- Test stacks are destroyed the same day.

## Approaches considered (decided)

| Decision | Options | Chosen | Why |
|---|---|---|---|
| Scope | Tier 1 / Tier 1 + 2 | Tier 1 + 2 | Owner's choice |
| Grafana | Amazon Managed Grafana / AMP + local Grafana | AMP + local Grafana (Docker, SigV4) | No Organizations, Identity Center or licence; same PromQL and dashboards-as-code learning |
| GitOps | Argo CD (pull) / GitHub Actions + OIDC (push) | Push-based CD | TripMate runs on ECS and AgentCore; Argo CD needs Kubernetes |
| Deploy trigger | On merge / manual with approval | PR plan; manual deploy and destroy behind an environment approval | Test stacks shouldn't deploy on every merge |
| Ops assistant | Bedrock Agent + Lambdas (Kira style) / MCP server + Lambda through the LLM gateway / AgentCore-hosted | MCP server + alarm-triggered Lambda; model calls through the gateway | Reuses TripMate's MCP and gateway patterns; read-only tools; its own budget |
| Metrics pipeline | Hand-written EMF / OpenTelemetry + ADOT collector to CloudWatch (EMF) and AMP | OpenTelemetry once; the collector fans out | Instrument once, export anywhere |
| IaC scanner | Checkov / Trivy config | Checkov | Rich Terraform policies and inline skips with reasons; Trivy stays on images |

## Design

### Phase 1: CI security and ISSUES.md

- **New CI jobs.** Every action is pinned to a commit SHA (supply-chain safety).
  - **secrets:** gitleaks over the full history (`fetch-depth: 0`). `.gitleaks.toml` allowlists
    only known test fixtures, such as the fake `sk-` keys in the tests.
  - **iac:** Checkov on `deploy/`, failing on any failed check. Deliberate test-stack choices are
    skipped inline (`#checkov:skip=CKV_AWS_...:<specific reason>`) next to the resource, for
    example no RDS deletion protection and no ALB access logs at test size. Real findings get
    fixed.
  - **images:** build the app and gateway images (no push) and run Trivy. Fail on CRITICAL/HIGH
    findings that have a fix (`ignore-unfixed: true`). Upload the SARIF to GitHub code scanning
    (free for public repos), and keep a CycloneDX SBOM as an artifact.
  - **workflows:** actionlint on `.github/workflows/`.
- **Dependabot** for GitHub Actions and pip, weekly.
- **`ISSUES.md`** at the repo root, one entry per real issue, each with problem, root cause, fix
  and lesson:
  - the EC2 security-group description charset;
  - the partial apply and the plan after a destroy;
  - the 7-minute CloudFront VPC origin delete;
  - the DNS failure on one API call;
  - JMESPath nested filters;
  - `(known after apply)` hiding task definitions;
  - the `password_wo` line;
  - RDS forcing TLS (`sslmode`);
  - LiteLLM's own database role;
  - the Cognito access token having no `aud`;
  - the LangGraph `error_handler` bug;
  - the Node 20 action deprecation;
  - the TLS-inspecting proxy during image builds.

### Phase 2: remote state, OIDC and CD

- **`deploy/bootstrap/`**, applied once from the laptop. Its own small state stays local; it holds
  no secrets.
  - S3 state bucket: versioning, SSE, all public access blocked, a policy denying non-TLS access,
    old versions expire after 30 days.
  - GitHub OIDC provider (`token.actions.githubusercontent.com`, audience `sts.amazonaws.com`).
  - Role **`tripmate-gha-plan`**:
    - trusted only for `repo:<owner>/<repo>:pull_request`;
    - AWS managed `ReadOnlyAccess` with explicit denies on data reads: S3 objects outside the
      state bucket, log events and queries, queue messages, table items, secret values, parameter
      decryption, and `kms:Decrypt`. Plus read on the state bucket. Terraform refresh needs only
      metadata reads.
    - PR plans run with `-lock=false`, so the role never writes. If refreshing a live stack needs
      a secret value, the PR plan uses `-refresh=false` instead of granting it.
  - Role **`tripmate-gha-deploy`**:
    - trusted only for `repo:<owner>/<repo>:environment:aws-test`;
    - `AdministratorAccess`, gated by the environment's required reviewer and 1-hour sessions.
      Better way, recorded for later: a least-privilege policy generated by IAM Access Analyzer
      from one deploy's CloudTrail.
- **Backends.** `deploy/ecs` and `deploy/agentcore` get `backend "s3"` with
  `key = "<plan>/terraform.tfstate"`, `use_lockfile = true` and `encrypt = true`. The bucket name
  comes from `-backend-config` (a GitHub variable, or a local untracked file). The owner migrates
  each plan once with `terraform init -migrate-state`: Plan A's state is empty; Plan B's holds an
  ECR repo and `random_id`.
- **GitHub setup.**
  - Environment `aws-test`, with the owner as required reviewer.
  - Environment secrets: the three tool API keys, which the owner sets with `gh secret set --env`.
  - Repository variables (not secret): region, state bucket, role ARNs.
- **Workflows.** Each has minimal `permissions`, `id-token: write` only where OIDC is used, and a
  concurrency group per plan.
  - **`plan.yml`** on pull requests touching `deploy/**`:
    - matrix `{ecs, agentcore}`;
    - assumes the plan role;
    - plans with placeholder values for the ephemeral tool keys (write-only, so the plan is
      unaffected);
    - comments the `Plan:` line and the resource addresses on the PR.
  - **`deploy.yml`** (`workflow_dispatch`, input `plan`, environment `aws-test`):
    - assumes the deploy role;
    - targeted apply of the ECR repos;
    - builds and pushes the images tagged with the commit SHA (native arm64 runners);
    - full apply.
    - Plan A extra steps: wait for stable services, run the gateway bootstrap task and check its
      exit code, print the outputs.
  - **`destroy.yml`** (`workflow_dispatch`, environment `aws-test`):
    - `terraform destroy`, with one retry after 5 minutes on a VPC or subnet
      `DependencyViolation`;
    - then a tag check by `Plan`.
- **Runbooks.** The laptop path keeps working (same backend). A "Deploy with GitHub Actions"
  section is added.

### Phase 3: observability

- **App instrumentation** (`tripmate/telemetry.py`). OpenTelemetry SDK with an OTLP exporter to
  the collector sidecar on `localhost`. It is a no-op unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set,
  so tests and local runs need nothing.
  - **Traces:**
    - FastAPI server spans;
    - a span per job (start/resume), with `run_id` as a span attribute;
    - child spans per graph node, per LLM call and per tool call. LLM-call attributes: model
      alias, token counts, `fallback_from`. Tool-call attributes: tool name, outcome.
    - W3C trace context travels API → SQS message attributes → worker, so one run is one trace.
  - **Metrics.** Low-cardinality attributes only (service, outcome, model alias, tool):
    - `runs_total{outcome}` and `run_step_seconds` (histogram);
    - `llm_calls_total{model,fallback}`, `llm_tokens_total{model,direction}` and
      `llm_cost_usd_total{model}`;
    - `tool_calls_total{tool,outcome}`;
    - `guardrail_blocks_total`.
- **ADOT collector sidecar** in the API, worker and gateway tasks, image pinned by digest.
  - Traces go to the `awsxray` exporter.
  - Metrics go to two exporters: `awsemf` (namespace `TripMate/<name>`, a dedicated metrics log
    group) and `prometheusremotewrite` to AMP (with `sigv4auth`).
  - Task roles gain `xray:PutTraceSegments`/`PutTelemetryRecords`, `aps:RemoteWrite` on the
    workspace only, and logs write on the metrics group.
- **LiteLLM gateway.** `callbacks: ["otel"]`, pointed at its sidecar, with message logging off so
  no prompt or response text leaves the gateway. This gets verified on the pinned 1.110.4 in the
  local rehearsal before use.
- **AMP and Grafana.**
  - An AMP workspace (`aws_prometheus_workspace`).
  - `observability/grafana/`: a Docker Compose file with Grafana OSS pinned, an AMP data source
    provisioned with SigV4 from the local AWS profile, and dashboard JSON in the repo (runs and
    outcomes, latency percentiles, LLM tokens and cost, fallbacks, tool failures).
  - Querying needs only `aps:QueryMetrics` and related read actions.
- **CloudWatch dashboard** (`aws_cloudwatch_dashboard`):
  - API RED from ALB metrics;
  - runs and failures, and p95 step latency;
  - LLM tokens, cost and fallbacks;
  - tool failures;
  - SQS depth and age;
  - ECS CPU/memory per service, RDS, and an alarm-status widget.
- **SLO alarms** (Terraform). All go to an alarms SNS topic, which is now always created. The ops
  Lambda subscribes to it; email is optional.
  - Run success: failed / (completed + failed) above 5% over 1 hour, with at least 10 runs (metric
    math with a sample guard).
  - Latency: p95 `run_step_seconds` above 60 s over 15 minutes.
  - API availability: 5xx / requests above 1% over 5 minutes.
  - The existing dead-letter and `llm-access-denied` alarms stay.
- **Transaction Search.** A one-time account setting, needed for Plan B and useful for Plan A
  spans. Use Terraform if the provider supports it; otherwise it is a runbook CLI step for the
  owner.
- **Plan B.** The AgentCore runtime container starts under the ADOT Python distro
  (`aws-opentelemetry-distro`, `opentelemetry-instrument`), which feeds AgentCore's built-in
  observability. Plan B has no sidecars, so it has no AMP export.

### Phase 4: TripMate Ops (AIOps)

- **`tripmate/ops/tools.py`**, read-only boto3 functions. Each output is bounded (lines and bytes),
  secret-redacted (reusing `logs.redact`) and wrapped as untrusted data.
  - `find_run(run_id)`: status, errors and timings for one run (Logs Insights).
  - `recent_errors(minutes)`: top error messages by count.
  - `alarm_states()`: TripMate alarms, their states and reasons.
  - `service_health()`: ECS desired/running counts, recent events and stopped-task reasons
    (Plan A); runtime status (Plan B).
  - `queue_status()`: jobs visible, in flight and oldest age, plus dead-letter depth.
  - `llm_usage(hours)`: tokens, cost, fallbacks and access denials from metrics.
  - `trace_summary(run_id)`: the slowest spans of a run.
  - Queries are fixed templates with validated parameters (a `run_id` pattern, bounded minutes).
    The model never writes a free-form query.
- **`tripmate/ops/mcp_server.py`**: a FastMCP stdio server exposing the tools, for Claude Code with
  the owner's AWS profile. The server only calls read APIs.
- **`tripmate/ops/triage.py` + Lambda** (`deploy/ecs/ops.tf`). The alarms SNS topic triggers the
  Lambda.
  - Packaging: a container image on the pinned Lambda Python base image.
  - Network: private subnets, its own security group (egress 443, plus 4000 to the gateway); the
    gateway allows 4000 from it.
  - Loop: bounded tool use, at most 6 tool calls and 60 s.
  - Model: calls go through the LLM gateway with a third virtual key, `tripmate-ops` (USD 1/day,
    low TPM/RPM).
  - Output: an RCA (summary, likely cause, evidence with timestamps, next steps for a person,
    confidence) published to an `ops-reports` SNS topic (email) and logged.
- **IAM, least privilege:**
  - `logs:StartQuery`/`GetQueryResults` on TripMate's log groups only;
  - `cloudwatch:DescribeAlarms`/`GetMetricData`;
  - ECS Describe/List on the cluster;
  - `sqs:GetQueueAttributes`; X-Ray read;
  - `sns:Publish` to the reports topic;
  - `secretsmanager:GetSecretValue` only on its own key's secret. That secret is `…/ops-llm-key`:
    ephemeral, write-only, versioned with `gateway_keys_version`. The bootstrap task registers
    the key.
- **Prompt-injection defences.** Tool output is untrusted data, and the system prompt says so.
  There are no write tools. The only output channel is an email to the owner. The RCA cites its
  evidence so a person can check it.

### Phase 5: blue/green for the Plan A API

- `aws_ecs_service.api` gets `deployment_configuration { strategy = "BLUE_GREEN",
  bake_time_in_minutes = 2 }` at test size, and a second (green) target group.
- An explicit production listener rule carries the traffic. ECS rewrites its weights, so Terraform
  ignores those changes on the rule.
- A test listener rule on a second listener port is used for the smoke hook.
- `load_balancer.advanced_configuration` holds `alternate_target_group_arn`,
  `production_listener_rule`, `test_listener_rule` and `role_arn`. The role trusts
  `ecs.amazonaws.com` and has `AmazonECSInfrastructureRolePolicyForLoadBalancers`.
- A lifecycle hook Lambda at the post-test-traffic-shift stage calls `/health/ready` and
  `/health/live` on the test listener. A failure rolls the deployment back.
- The worker and gateway keep rolling deployments.
- Exact argument names are checked against the pinned provider version's docs before the code is
  written.

### Phase 6: deploy and test

- **Plan A through `deploy.yml`. Checks:**
  - the PR plan comment appeared;
  - the images are tagged with the commit SHA;
  - the dashboard fills up during a test plan;
  - a run's trace is visible end to end;
  - local Grafana shows AMP metrics;
  - an alarm forced with `aws cloudwatch set-alarm-state` produces an emailed RCA;
  - the MCP server answers "what happened to run X";
  - a second deploy with a new image passes the hook and shifts traffic blue/green.
- **`destroy.yml`**, then the tag check.
- **Plan B through `deploy.yml`** (AgentCore), with its observability and the ops tools' Plan B
  path. Then destroy.

## Decisions after the builder check

1. **Plan B scope** (owner approved, 2 Jan):
   - Plan B gets traces (AgentCore observability).
   - It gets the same metrics, written as EMF log lines by `tripmate/telemetry.py`, because
     AgentCore has no collector.
   - It gets its own dashboard and SLO alarms, and the MCP tools' Plan B path.
   - The auto-triage Lambda stays in Plan A only: its model calls go through the LLM gateway,
     which Plan B doesn't have.
2. **Public logs.** Actions logs on a public repo are public, so the workflows:
   - mask the account ID (`::add-mask::`, from `sts get-caller-identity`);
   - keep role ARNs in secrets, which GitHub masks automatically;
   - post only the `Plan:` line and the resource addresses;
   - never print full plans or outputs that contain ARNs, and upload no plan artifacts.
3. **Network.** Plan A's private subnets already route through the NAT gateway, so the ops Lambda
   needs no extra interface endpoints. The blue/green hook Lambda runs in the private subnets, and
   the ALB security group admits the test port only from the hook's security group.
4. **Plan role threat model.** Only collaborators with write access can open same-repo PRs, and
   GitHub issues no OIDC token to fork PRs. Even so, the plan role is narrowed as in Phase 2, so a
   tampered workflow can read metadata but no data.
5. **First CD run.** Phase 2 splits into two PRs.
   - PR 2a adds `deploy/bootstrap/`, the backend blocks and the runbook steps.
   - The owner then applies the bootstrap, migrates both states, and sets up the environment, the
     secrets and the `CD_ENABLED` variable.
   - PR 2b adds the workflows. `plan.yml` runs only when `vars.CD_ENABLED == 'true'`, so CI stays
     green on any PR opened before the bootstrap.
6. **Metric source for alarms and TripMate Ops.** Both read CloudWatch (EMF) only; TripMate Ops
   needs no `aps:*` permissions. Metric names and dimensions are defined once in
   `tripmate/telemetry.py`, and a test checks that every Terraform alarm references a defined name
   with matching dimensions.
7. **Test listener.** Port 8080 on the internal ALB, reachable only from the hook Lambda's security
   group. The CloudFront VPC origin keeps using port 80, so test traffic never leaves the VPC.

## Security review

| Area | Risk | Control |
|---|---|---|
| CI identity | Stolen or long-lived keys | OIDC only. Subjects pinned to PRs (plan) or the `aws-test` environment (deploy). 1-hour sessions |
| PR plans | A PR changes infra or reads secrets | Read-only role, no `GetSecretValue`, `-lock=false` |
| Deploys | Broad deploy role | Required reviewer on the environment. Least-privilege policy from Access Analyzer as a follow-up |
| State | Leaks or loss | Private bucket, TLS-only, versioned, encrypted. Write-only secrets keep values out of state |
| Supply chain | Compromised actions or images | SHA-pinned actions, digest-pinned images, Trivy gate, SBOM, Dependabot |
| Telemetry | User data in spans or labels | No prompt or response text. IDs only on spans. LiteLLM message logging off |
| TripMate Ops | Injection or over-reach | Read-only IAM scoped to TripMate resources, untrusted wrapping, bounded loop, its own budgeted key, email-only output |
| Blue/green | A bad version takes traffic | Smoke hook on the test listener, automatic rollback, bake time |
| Local Grafana | Broad laptop credentials | Use a profile limited to `aps:Query*` / `aps:Get*` |

## Cost (estimates, us-east-1, a test stack for a few hours)

- GitHub Actions: free for a public repo. S3 state: cents a month.
- CloudWatch: the first 3 dashboards are free. Custom metrics are about 15 at USD 0.30/month each,
  prorated: cents for a day. Transaction Search indexes 1% of spans free.
- X-Ray: the first 100,000 traces a month are free.
- AMP: USD 0.90 per 10 million samples ingested, which is cents for a test. A workspace has no
  hourly charge.
- Collector sidecars: roughly USD 0.02/hour extra at test size.
- Lambda: negligible. Model tokens per triage: about USD 0.01-0.05.
- Blue/green: a second API task runs for the bake time.

## Testing

- TDD for all Python, including:
  - telemetry is a no-op by default;
  - metric names and their allowed attributes;
  - trace context survives the SQS hop;
  - ops tools against stubbed boto3 (botocore `Stubber`), with bounds and redaction;
  - the triage loop with a fake model, covering limits, RCA shape and untrusted wrapping;
  - the MCP server's tool list.
- Terraform text tests, as today. Examples: the plan role has no `GetSecretValue`, the OIDC
  subjects, a collector on three tasks, the blue/green settings. Plus `terraform validate` and
  Checkov in CI.
- A local rehearsal: Docker Compose with the ADOT collector using the debug exporter, to see spans
  and metrics without AWS; and the gateway's `otel` callback on 1.110.4.

## Left to the builder

- Exact provider arguments and whether Terraform supports Transaction Search.
- Collector component versions.
- The Checkov skip list: which findings are fixed and which are skipped with a reason.
- Dashboard and Grafana panel layout.
- `ISSUES.md` wording and the PR comment format.

## CI/CD covers both plans

- `plan.yml` plans both stacks on every PR that touches `deploy/**` (matrix `ecs`, `agentcore`).
- `deploy.yml` and `destroy.yml` take the plan as an input. Plan A builds the app, gateway and ops
  images; Plan B builds the agent image.
- Both plans use the same OIDC roles, the same state bucket (different keys) and the same
  approval gate.

## Diagrams and docs (owner's request, 2 Jan)

Each phase updates the docs and diagrams it changes, so the architecture and the workflows stay
easy to follow.
- **New diagram tabs in `TRIPMATE-ARCHITECTURE.html`** (built by `cloud/`):
  - CI/CD: PR → checks → plan comment → manual deploy → OIDC → AWS, for both plans;
  - observability pipeline: app → ADOT → X-Ray, CloudWatch and AMP → local Grafana; Plan B
    through AgentCore;
  - TripMate Ops triage: alarm → SNS → Lambda → read-only tools → gateway → RCA email;
  - blue/green: test listener, smoke hook, traffic shift, rollback.
- **Updated tabs:** the Plan A architecture (collector sidecars, AMP, ops Lambda, second target
  group) and Plan B (observability, metrics).
- **Docs:** the README (architecture, CI/CD, observability and ops sections), both runbooks,
  `ISSUES.md`, and a short "how to investigate an incident" guide for TripMate Ops.

## Order and PRs

One PR per phase (1 → 5, with Phase 2 split into 2a and 2b), each with green CI and its own
review, then Phase 6. Runbooks, README
and diagrams are updated in the phase that changes them.

## What the CV may say, after Phase 6 passes

"Added GitHub-OIDC-based CD with PR plans and approval-gated deploys; OpenTelemetry tracing and
metrics (ADOT to X-Ray, CloudWatch and Amazon Managed Prometheus) with SLO alarms; ECS blue/green
with a smoke-test hook; CI security gates (gitleaks, Checkov, Trivy); and an AIOps assistant (MCP
server + alarm-triggered Lambda) that triages incidents with read-only tools through the LLM
gateway."
