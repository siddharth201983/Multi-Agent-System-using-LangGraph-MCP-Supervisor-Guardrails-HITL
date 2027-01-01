# Plan A runbook: TripMate on Amazon ECS Fargate

The classic container design: CloudFront and WAF in front, an **internal**
ALB reached through a CloudFront VPC origin, an API service and a worker
service on Fargate (ARM64), SQS between them, RDS PostgreSQL for checkpoints
and runs, a NAT gateway for the tool APIs, and a VPC endpoint for Bedrock.

Deploy, test, then **destroy as soon as you're done**: unlike Plan B, this one
costs money every hour it exists (about USD 0.18/hour at test size).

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

## 3. Create the image repository, then build and push the app

```bash
terraform init
terraform validate
terraform apply -target=aws_ecr_repository.app
```

Review: it should create only `random_id.suffix` and `aws_ecr_repository.app`.

```bash
REPO="$(terraform output -raw ecr_repository_url)"
aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO%%/*}"
B=(--platform linux/arm64 --secret id=extra_ca,src="$REQUESTS_CA_BUNDLE")
cd ../..
docker buildx build "${B[@]}" -t "$REPO:v1" --push .
cd deploy/ecs
```

One image runs both services (the worker starts with `python -m
tripmate.worker`). It must be `linux/arm64`: the tasks run on Graviton. The
`--secret` passes your TLS-inspecting proxy's CA to `pip` during the build only;
without such a proxy, set `B=(--platform linux/arm64)` instead.

## 4. Deploy everything else

```bash
terraform plan -out=tripmate.plan
```

Review before applying:

- 65 to add at test size (67 with `alarm_email` set, 2 more with `ha = true`;
  step 3 already made 2), **0 to change, 0 to destroy**.
- `aws_db_instance.main`: `multi_az = false`, `db.t4g.micro`, no password
  anywhere (RDS manages it in Secrets Manager).
- `aws_lb.internal`: `internal = true`.
- `aws_secretsmanager_secret_version.tool_keys`: the value shows as write-only.
- One `aws_nat_gateway` (test size).

```bash
terraform apply tripmate.plan
```

The database takes 5-10 minutes; CloudFront goes live a few minutes after
`apply` returns.

## 5. Create a test user (no public sign-up)

```bash
POOL="$(terraform output -raw user_pool_id)"
P=(--user-pool-id "$POOL" --username tester@example.com)
aws cognito-idp admin-create-user "${P[@]}" --message-action SUPPRESS
printf 'Password (12+ chars, upper, lower, digit): '; read -rs PW; echo
aws cognito-idp admin-set-user-password "${P[@]}" --password "$PW" --permanent
unset PW
```

## 6. Test

Both services should be running:

```bash
C="$(terraform output -raw cluster)"
Q='services[].[serviceName,runningCount,desiredCount]'
aws ecs describe-services --cluster "$C" --services api worker --query "$Q" --output table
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
```

Optional, the full design: `terraform apply -var ha=true` adds the second
NAT, converts RDS to Multi-AZ (10-20 minutes) and runs two of each task.
`terraform apply -var ha=false` goes back.

## 7. Destroy (as soon as you're done)

Same shell, so the `TF_VAR_` keys are still set (in a new shell Terraform asks
for them; any text works for a destroy).

```bash
terraform destroy
```

It takes 15-20 minutes (the database, then CloudFront, then its VPC origin).
If it ends with `DependencyViolation` on the VPC or a subnet, CloudFront's
service-managed network interfaces were still detaching: wait 5 minutes and
run `terraform destroy` again. Then check nothing tagged `Project=tripmate`
is left:

```bash
T=(--tag-filters Key=Project,Values=tripmate)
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

ECS rolls each service: new tasks must pass the health check before old ones
stop, and the deployment circuit breaker rolls back a version that keeps
failing. The worker drains for up to 120 seconds on the way out.

## If something goes wrong

| Symptom | Likely cause and fix |
|---|---|
| Apply fails just after creating a role (AccessDenied) | IAM changes take a few seconds to spread. Run `terraform apply` again. |
| Tasks start and stop again | Read the log: `Invalid TripMate settings` names the bad setting; `exec format error` means the image wasn't built for `linux/arm64`. |
| CloudFront returns 502 or 504 | The API task isn't healthy yet (check step 6), or the VPC origin is still deploying (up to about 10 minutes after create). |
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
| WAF (web ACL + 3 rules) | about USD 0.01/hour | about USD 0.01/hour |
| **Total while it exists** | **about USD 0.18/hour (USD 4.3/day)** | **about USD 0.31/hour** |
| Per plan: Claude (Haiku + Sonnet) and the guardrail | about USD 0.05-0.10 | same |
