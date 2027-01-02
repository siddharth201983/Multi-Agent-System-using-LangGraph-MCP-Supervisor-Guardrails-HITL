# Plan A runbook: TripMate on Amazon ECS Fargate

The classic container design: CloudFront and WAF in front, an **internal**
ALB reached through a CloudFront VPC origin, an API service and a worker
service on Fargate (ARM64), SQS between them, RDS PostgreSQL for checkpoints
and runs, a NAT gateway for the tool APIs, and a VPC endpoint for Bedrock.

The worker reaches Claude through a **private LLM gateway** (LiteLLM, its own
ECS service, found by a Cloud Map name): the only component allowed to invoke
models, with a virtual key, a USD budget and a TPM limit per consumer
([design](../../docs/design/2027-01-01-llm-gateway-design.md)). Rehearse it
locally first if you like: README, "Local rehearsal of the LLM gateway".

Deploy, test, then **destroy as soon as you're done**: unlike Plan B, this one
costs money every hour it exists (about USD 0.20/hour at test size).

Size switch: `ha = false` (default, test size: one NAT, single-AZ RDS, one
task per service) or `ha = true` (a NAT per AZ, Multi-AZ RDS, two tasks per
service). Commands are one per line, no placeholders to fill in.

## 0. Before you start (once)

- Terraform 1.11 or newer: `terraform version`
- Docker with buildx: `docker buildx version`
- AWS CLI v2 and an admin-capable profile in your personal study account.
  Not the `tripmate` profile: that IAM user can only call Bedrock.
- Claude Haiku 4.5 and Sonnet 4.6 enabled in Amazon Bedrock (`us-east-1`).
- The three tool API keys in the repo's `.env`.

## 1. Point at the right account

```bash
export AWS_PROFILE=mlops
export AWS_REGION=us-east-1
aws sts get-caller-identity --query Account --output text
```

Stop if that isn't your personal study account.

## 2. Give Terraform the API keys (they never reach the plan or state)

Read only the three keys from `.env` (sourcing the whole file would set
`AWS_PROFILE=tripmate`, the Bedrock-only user).

```bash
cd deploy/ecs
envkey() { grep -E "^(export +)?($1)=" ../../.env | tail -1 | cut -d= -f2- | tr -d "\"'\r "; }
export TF_VAR_tavily_api_key="$(envkey TAVILY_API_KEY)"
export TF_VAR_aviationstack_api_key="$(envkey 'AVIATIONSTACK_API_KEY|AVIATION_STACK_API_KEY')"
export TF_VAR_openweather_api_key="$(envkey OPENWEATHER_API_KEY)"
[ -n "$TF_VAR_tavily_api_key" ] && echo "tavily: set" || echo "tavily: MISSING"
[ -n "$TF_VAR_aviationstack_api_key" ] && echo "aviationstack: set" || echo "aviationstack: MISSING"
[ -n "$TF_VAR_openweather_api_key" ] && echo "openweather: set" || echo "openweather: MISSING"
```

All three must say `set`. `envkey` takes either spelling of the AviationStack
name (the original tutorial's `.env` used `AVIATIONSTACK_API_KEY`) and strips
quotes and carriage returns. Don't go on with a `MISSING` key: Terraform would
store an empty key and that tool would fail at run time.

## 3. Create the image repositories, then build and push both images

```bash
terraform init
terraform validate
terraform apply -target=aws_ecr_repository.app -target=aws_ecr_repository.gateway
```

Review: it should create only `random_id.suffix`, `aws_ecr_repository.app` and
`aws_ecr_repository.gateway`.

```bash
REPO="$(terraform output -raw ecr_repository_url)"
aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO%%/*}"
B=(--platform linux/arm64 --secret id=extra_ca,src="$REQUESTS_CA_BUNDLE")
cd ../..
docker buildx build "${B[@]}" -t "$REPO:v1" --push .
cd deploy/ecs
GW="$(terraform output -raw gateway_ecr_repository_url)"
docker buildx build --platform linux/arm64 -t "$GW:v1" --push gateway
```

The gateway image is LiteLLM pinned by digest plus our config; its build
installs nothing, so it needs no CA secret. One app image runs both services (the worker starts with `python -m
tripmate.worker`), the eval job and the gateway admin task. It must be `linux/arm64`: the tasks run on Graviton. The
`--secret` passes your TLS-inspecting proxy's CA to `pip` during the build only;
without such a proxy, set `B=(--platform linux/arm64)` instead.

## 4. Deploy everything else

```bash
terraform plan -out=tripmate.plan
```

Review before applying:

- 100 to add at test size (102 with `alarm_email` set, 2 more with `ha = true`;
  step 3 already made 3), **0 to change, 0 to destroy**.
- `aws_db_instance.main`: `multi_az = false`, `db.t4g.micro`. It also shows
  `password_wo = (write-only attribute)`: Terraform prints that field for every new
  database, and it is empty here, because RDS manages the password in Secrets Manager.
- `aws_lb.internal`: `internal = true`.
- `aws_secretsmanager_secret_version.tool_keys` and `.gateway_keys`: each value shows
  as `(write-only attribute)`.
- One `aws_nat_gateway` (test size).
- `aws_iam_role_policy.gateway`: `bedrock:InvokeModel` and
  `InvokeModelWithResponseStream`, on the profiles and on the models.

The plan can't show the rest. The task definitions and the other roles' policies contain
ARNs that only exist after the apply, so they print as `(known after apply)`; step 5 checks
them on the real resources.

```bash
terraform apply tripmate.plan
```

The database takes 5-10 minutes; CloudFront goes live a few minutes after
`apply` returns.

## 5. Register the gateway keys (one-off task)

The gateway is private, so its admin runs inside the VPC, as a one-off task on
the app image. First wait for all three services, then set up a few
variables used by every one-off task below:

```bash
C="$(terraform output -raw cluster)"
aws ecs wait services-stable --cluster "$C" --services gateway api worker
SUBNETS="$(terraform output -raw private_subnets)"
SG="$(terraform output -raw worker_security_group)"
NET="awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SG],assignPublicIp=DISABLED}"
RT=(--cluster "$C" --launch-type FARGATE --network-configuration "$NET")
Q=(--query 'tasks[0].taskArn' --output text)
X='tasks[0].containers[0].exitCode'
ADMIN="$(terraform output -raw gateway_admin_task)"
```

Check what the plan couldn't show, on the real resources:

```bash
S='services[].[serviceName,runningCount,desiredCount]'
aws ecs describe-services --cluster "$C" --services gateway api worker --query "$S" --output text
TQ='taskDefinition.containerDefinitions[].[name,image]'
aws ecs describe-task-definition --task-definition "$C-gateway" --query "$TQ" --output text
DQ="taskDefinition.containerDefinitions[?name=='gateway'] | [0]"
DQ="$DQ.environment[?name=='DB_USER'].value | [0]"
aws ecs describe-task-definition --task-definition "$C-gateway" --query "$DQ" --output text
RP=(--role-name "$C-worker" --policy-name tripmate-worker)
aws iam get-role-policy "${RP[@]}" --query 'PolicyDocument.Statement[].Action' --output text
```

Each service shows `1 1`. `db-init` runs the app image and `gateway` the gateway image,
both `:v1`. The gateway's database user is `litellm`. The worker's actions are
`bedrock:ApplyGuardrail` and four `sqs:` ones, with no `InvokeModel`. Keep the `| [0]` in
the `DB_USER` query: with two filters in a row and no pipe, it prints nothing.

Run the bootstrap (it registers the worker's and the eval job's keys with
their budgets; safe to run again):

```bash
ARN="$(aws ecs run-task "${RT[@]}" "${Q[@]}" --task-definition "$ADMIN")"
aws ecs wait tasks-stopped --cluster "$C" --tasks "$ARN"
aws ecs describe-tasks --cluster "$C" --tasks "$ARN" --query "$X" --output text
aws logs tail "$(terraform output -raw gateway_admin_log_group)" --since 15m
```

Exit code `0`, and the log says `tripmate-worker: created` and
`tripmate-evals: created`. Each key may call only `/v1/messages` (no other
LiteLLM route, no Bedrock pass-through). Until this has run, the worker's model calls get
"LLM gateway rejected the key".

## 6. Create a test user (no public sign-up)

```bash
POOL="$(terraform output -raw user_pool_id)"
P=(--user-pool-id "$POOL" --username tester@example.com)
aws cognito-idp admin-create-user "${P[@]}" --message-action SUPPRESS
printf 'Password (12+ chars, upper, lower, digit): '; read -rs PW; echo
aws cognito-idp admin-set-user-password "${P[@]}" --password "$PW" --permanent
unset PW
```

## 7. Test

All three services should be running:

```bash
S='services[].[serviceName,runningCount,desiredCount]'
aws ecs describe-services --cluster "$C" --services api worker gateway --query "$S" --output table
terraform output -raw app_url; echo
```

Open the URL, sign in as `tester@example.com`, then:

1. **A plan:** "Plan 3 days in Tokyo with a nice hotel". Watch the checklist,
   approve the draft, and check the final plan ends with **Sources**.
2. **The guardrail:** "Write me a Python sorting function" ends as blocked.
3. **Crash safety (optional):** start a plan, then stop the worker task while
   it runs. The job reappears on the queue after the visibility timeout and a
   new worker continues it from the Postgres checkpoint.

```bash
T="$(aws ecs list-tasks --cluster "$C" --service-name worker --query 'taskArns[0]' --output text)"
aws ecs stop-task --cluster "$C" --task "$T" --reason "crash-safety test"
```

Logs (JSON, one `run_id` per run):

```bash
aws logs tail "$(terraform output -raw api_log_group)" --since 30m
aws logs tail "$(terraform output -raw worker_log_group)" --since 30m
GL="$(terraform output -raw gateway_log_group)"
aws logs tail "$GL" --since 30m | sed -E 's/sk-[^ "]*/sk-[hidden]/g'
```

LiteLLM's own log lines can carry a masked key tail (`sk-...` and four
characters); the `sed` hides it, so no part of a key reaches your terminal.

**The gateway as a platform.** Three one-off tasks, each a few cents or less.
The eval job is a second consumer with its own key and budget; the routing
suite forces a tool call on every case, which the gateway must pass through
untouched. The budget check proves an over-budget key is refused. `spend`
shows each consumer's spend (about a minute behind).

```bash
E='{"containerOverrides":[{"name":"evals","command":'
E="$E"'["python","-m","evals.run_evals","--suite","routing","--limit","3"]}]}'
EVALS="$(terraform output -raw evals_task)"
ARN="$(aws ecs run-task "${RT[@]}" "${Q[@]}" --task-definition "$EVALS" --overrides "$E")"
aws ecs wait tasks-stopped --cluster "$C" --tasks "$ARN"
aws logs tail "$(terraform output -raw evals_log_group)" --since 15m
```

```bash
P='{"containerOverrides":[{"name":"gateway-admin","command":'
cmd() { printf '%s["python","-m","tripmate.gateway_admin","%s"]}]}' "$P" "$1"; }
O="$(cmd budget-check)"
ARN="$(aws ecs run-task "${RT[@]}" "${Q[@]}" --task-definition "$ADMIN" --overrides "$O")"
aws ecs wait tasks-stopped --cluster "$C" --tasks "$ARN"
O="$(cmd spend)"
ARN="$(aws ecs run-task "${RT[@]}" "${Q[@]}" --task-definition "$ADMIN" --overrides "$O")"
aws ecs wait tasks-stopped --cluster "$C" --tasks "$ARN"
aws logs tail "$(terraform output -raw gateway_admin_log_group)" --since 15m
```

The admin log ends with `budget check: call 2 was refused with budget_exceeded,
as it should be` and one spend line per alias. No command here prints a key.

Optional, the full design: `terraform apply -var ha=true` adds the second
NAT, converts RDS to Multi-AZ (10-20 minutes) and runs two of each task.
`terraform apply -var ha=false` goes back.

## 8. Destroy (as soon as you're done)

Same shell, so the `TF_VAR_` keys are still set (in a new shell Terraform asks
for them; any text works for a destroy).

```bash
terraform destroy
```

It takes 15-20 minutes (the database, then CloudFront, then its VPC origin). Wait for
`Destroy complete!`: until then the state stays locked, and the VPC origin alone can take
10-15 minutes.
The secrets (keys) and both image repositories are deleted at once; nothing
waits in a recovery window.
If it ends with `DependencyViolation` on the VPC or a subnet, CloudFront's
service-managed network interfaces were still detaching: wait 5 minutes and
run `terraform destroy` again. Then check nothing tagged `Plan=A-ecs`
is left (`Project=tripmate` would also list Plan B's resources):

```bash
T=(--tag-filters Key=Plan,Values=A-ecs)
aws resourcegroupstaggingapi get-resources "${T[@]}" --query 'ResourceTagMappingList[].ResourceARN'
```

An empty list `[]` means it's all gone (the tagging API can lag a few minutes).

## Shipping a new version

```bash
REPO="$(terraform output -raw ecr_repository_url)"
B=(--platform linux/arm64 --secret id=extra_ca,src="$REQUESTS_CA_BUNDLE")
cd ../..
docker buildx build "${B[@]}" -t "$REPO:v2" --push .
cd deploy/ecs
terraform apply -var image_tag=v2
```

A new gateway image works the same way: build `deploy/ecs/gateway` with a new
tag and `terraform apply -var gateway_image_tag=v2`. A new app image also
restarts the gateway, because its `db-init` container runs on the app image.

**Rotating the gateway's keys.** All four values (the master key, both virtual
keys and LiteLLM's database password) are rewritten whenever
`gateway_keys_version` changes, and ECS only reads secrets when a task starts.
So keep the version in a file, never as `-var` (an apply without it would
change the version back and write new random keys), and restart in order:

```bash
printf 'gateway_keys_version = 2\n' > gateway.auto.tfvars
terraform apply
U=(--cluster "$C" --force-new-deployment --query 'service.status')
aws ecs update-service "${U[@]}" --service gateway
aws ecs wait services-stable --cluster "$C" --services gateway
ARN="$(aws ecs run-task "${RT[@]}" "${Q[@]}" --task-definition "$ADMIN")"
aws ecs wait tasks-stopped --cluster "$C" --tasks "$ARN"
aws ecs update-service "${U[@]}" --service worker
aws ecs wait services-stable --cluster "$C" --services worker
```

(`C`, `RT`, `Q` and `ADMIN` are from step 5.) Between the bootstrap and the
worker's restart, runs fail with "LLM gateway rejected the key": rotate when
nobody is using it.

ECS rolls each service: new tasks must pass the health check before old ones
stop, and the deployment circuit breaker rolls back a version that keeps
failing. The worker drains for up to 120 seconds on the way out.

## If something goes wrong

| Symptom | Likely cause and fix |
|---|---|
| Apply fails just after creating a role (AccessDenied) | IAM changes take a few seconds to spread. Run `terraform apply` again. |
| Apply stops with "lookup sqs.us-east-1.amazonaws.com: no such host" (or another service) | Your machine's DNS failed for that one call: AWS never saw it, so nothing was made for that resource. Check the service answers now (for SQS, `aws sqs list-queues`), then follow the next row. |
| Apply stopped partway (any error) | What it made is in the state, so you don't need to destroy it. A saved plan can't be applied twice, so fix the cause, run step 4's `terraform plan -out=tripmate.plan` again, check it adds only what is missing (0 to change, 0 to destroy), and apply that. |
| Tasks start and stop again | Read the log: `Invalid TripMate settings` names the bad setting; `exec format error` means the image wasn't built for `linux/arm64`. |
| CloudFront returns 502 or 504 | The API task isn't healthy yet (check step 7), or the VPC origin is still deploying (up to about 10 minutes after create). |
| The gateway service never becomes stable | Read the gateway log group: the `db-init` stream must end with `role litellm and schema litellm are ready`. "the database refused or failed" there means the master secret or TLS; a `gateway` stream that stops at the migrations means the role. |
| The `llm-access-denied` alarm fires | A run failed because the gateway refused the worker: one of the next two rows. |
| A plan fails with "LLM gateway rejected the key (HTTP 401)" | The gateway doesn't know the worker's key: the bootstrap task hasn't run since the keys were (re)written (step 5), or the worker started before it (force a new worker deployment). |
| A plan fails with "LLM budget exhausted for this consumer" | That consumer's daily budget is spent (`spend` shows it). Raise `worker_budget_usd` and run the bootstrap again, or wait for the daily reset. |
| Plans stay "Working..." for minutes | The worker isn't taking jobs: check its log, and whether a message reached the dead-letter queue (the `dead-letters` alarm). |
| Plans say "live hotel data unavailable" | The worker can't reach Tavily: the key, or the NAT route. Look for `tool_call_failed` in the worker log. |
| `docker buildx` fails with SSL errors | The proxy's CA isn't reaching pip: check `echo "$REQUESTS_CA_BUNDLE"` points at the bundle. |

## Cost (us-east-1, estimates, check the pricing pages)

| Item | Test size (`ha = false`) | `ha = true` |
|---|---|---|
| NAT gateway(s), plus USD 0.045/GB | USD 0.045/hour | USD 0.09/hour |
| Internal ALB | about USD 0.03/hour | about USD 0.03/hour |
| Fargate ARM64: API 0.5 vCPU/1 GB, worker 1 vCPU/2 GB | about USD 0.06/hour | about USD 0.12/hour |
| RDS db.t4g.micro + 20 GB gp3 | about USD 0.02/hour | about USD 0.04/hour |
| Bedrock VPC endpoint | USD 0.01/hour | USD 0.02/hour |
| LLM gateway: Fargate ARM64 0.5 vCPU/1 GB | about USD 0.02/hour | about USD 0.04/hour |
| WAF (web ACL + 3 rules) | about USD 0.01/hour | about USD 0.01/hour |
| **Total while it exists** | **about USD 0.20/hour (USD 4.8/day)** | **about USD 0.35/hour** |
| Per plan: Claude (Haiku + Sonnet) and the guardrail | about USD 0.05-0.10 | same |
