# Plan B runbook: TripMate on Amazon Bedrock AgentCore

Deploy, test, then **destroy as soon as you're done**. Every command runs from
your own terminal; nothing here touches any account except the one step 1
prints. Commands are one per line, no placeholders to fill in.

What gets created (58 resources, region `us-east-1`): CloudFront + WAF +
S3 (UI), Cognito, API Gateway HTTP API + the BFF Lambda + a DynamoDB table,
the AgentCore Runtime (agent container from ECR) with a pinned `prod`
endpoint, AgentCore Memory, AgentCore Gateway with three tool targets, three
API keys in AgentCore Identity, and a pinned Bedrock Guardrail version.

Time: about 15 minutes end to end. Cost while it's up: well under USD 1 a day
idle (mostly WAF and the Identity secrets); each plan costs roughly
USD 0.05-0.10 of Claude tokens. See "Cost" at the end.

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

Read only the three keys from `.env`. Don't `source` the whole file: it sets
`AWS_PROFILE=tripmate`, which would switch Terraform to the Bedrock-only user.

```bash
cd deploy/agentcore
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

## 3. Create the image repository, then build and push the agent

The runtime can only be created once its image exists, so the repository
comes first, on its own.

```bash
terraform init
terraform validate
terraform apply -target=aws_ecr_repository.agent
```

Review: it should create only `random_id.suffix` and `aws_ecr_repository.agent`.

```bash
REPO="$(terraform output -raw ecr_repository_url)"
aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO%%/*}"
cd ../..
B=(--platform linux/arm64 --secret id=extra_ca,src="$REQUESTS_CA_BUNDLE")
docker buildx build "${B[@]}" -f Dockerfile.agentcore -t "$REPO:v1" --push .
cd deploy/agentcore
```

The `--secret` passes your TLS-inspecting proxy's CA bundle to `pip` during
the build only (it is not stored in the image). Without such a proxy, set
`B=(--platform linux/arm64)` instead.

## 4. Deploy everything else

```bash
terraform plan -out=tripmate.plan
```

Review before applying:

- 56 to add (step 3 already made the other 2), **0 to change, 0 to destroy**.
- The runtime's image ends in `:v1`, and the endpoint is named `prod`.
- The three `api_key_wo` values show as write-only, never as text.
- Nothing outside the `tripmate-` names.

```bash
terraform apply tripmate.plan
```

CloudFront takes a few more minutes to go live after `apply` returns.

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

```bash
terraform output -raw app_url; echo
```

Open the URL, sign in as `tester@example.com`, then:

1. **A plan:** "Plan 3 days in Tokyo with a nice hotel". The checklist ticks
   through safety check, hotels and weather (in parallel), draft, self-review.
   Approve: the final plan ends with a **Sources** list.
2. **The guardrail:** "Write me a Python sorting function" ends as blocked.
3. **A revision:** on a new draft, press Revise with feedback. Wait more than
   15 minutes first if you want to see a recycled microVM resume the run from
   AgentCore Memory.

Logs:

```bash
PFX="$(terraform output -raw agent_log_group_prefix)"
Q='logGroups[0].logGroupName'
LG="$(aws logs describe-log-groups --log-group-name-prefix "$PFX" --query "$Q" --output text)"
aws logs tail "$LG" --since 30m
aws logs tail "/aws/lambda/$(terraform output -raw bff_function)" --since 30m
```

Agent log lines are JSON with a `run_id`, so one run is one filter in
CloudWatch Logs Insights: `filter run_id = "run-..."`.

Optional, for traces: CloudWatch console, Settings, **Transaction Search**,
Enable (account-wide, once). The agent image already runs the AWS
OpenTelemetry distro.

## 7. Destroy (as soon as you're done)

Same shell, so the `TF_VAR_` keys are still set (in a new shell Terraform asks
for them; any text works for a destroy).

```bash
terraform destroy
```

Then remove what AgentCore created on its own (its log groups):

```bash
PFX=/aws/bedrock-agentcore/runtimes/tripmate
aws logs describe-log-groups --log-group-name-prefix "$PFX" --query 'logGroups[].logGroupName' 
```

Delete each group it lists with
`aws logs delete-log-group --log-group-name` followed by the name. Finally,
check that nothing tagged `Project=tripmate` is left:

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
docker buildx build "${B[@]}" -f Dockerfile.agentcore -t "$REPO:v2" --push .
cd deploy/agentcore
terraform apply -var image_tag=v2
```

The runtime gets a new version and `prod` moves to it. Rollback is the same
command with `image_tag=v1`. Image tags are immutable, so `v1` is still exactly
what it was.

## If something goes wrong

| Symptom | Likely cause and fix |
|---|---|
| Apply fails just after creating a role (AccessDenied, "role cannot be assumed") | IAM changes take a few seconds to spread. Run `terraform apply` again. |
| `docker buildx` fails with SSL errors | The proxy's CA isn't reaching pip: check `echo "$REQUESTS_CA_BUNDLE"` points at the bundle. |
| Runtime create fails: image not found | Step 3 wasn't done, or the tag differs from `image_tag` (default `v1`). |
| A gateway target fails to create | The gateway lists tools with the key at creation: a wrong or empty key. Fix `.env`, re-export, `terraform apply -var api_keys_version=2`. |
| Plans say "live hotel data unavailable" | Gateway reached Tavily but was refused: check the key, then the agent logs for `tool_call_failed`. |
| BFF log says `boto3_without_agentcore` | The Lambda runtime's boto3 is too old: bundle one (see below). |
| Sign-in loops back to Cognito | The callback URL must be the CloudFront URL exactly: re-run `terraform apply`. |
| `403 Forbidden` calling the execute-api URL directly | Expected: only CloudFront (with its secret header) may call the API. |

### Bundling boto3 into the BFF (only if the Lambda's own is too old)

```bash
mkdir -p build/bff/tripmate
python3 -m pip install --target build/bff boto3==1.45.9
cd ../../tripmate
cp __init__.py runs.py logs.py bff.py ../deploy/agentcore/build/bff/tripmate/
cd ../deploy/agentcore
```

Then in `bff.tf` replace the four `source { ... }` blocks of `archive_file.bff`
with `source_dir = "${path.module}/build/bff"`, and run `terraform apply`.

## Cost (us-east-1, estimates, check the pricing pages)

| Item | While idle | Per plan |
|---|---|---|
| WAF (web ACL + 3 rules) | about USD 0.27/day | requests: negligible |
| AgentCore Identity secrets (3, Secrets Manager) | about USD 0.04/day | |
| CloudFront, S3, DynamoDB, API Gateway, Lambda, Cognito | cents or free tier | negligible |
| AgentCore Runtime | 0 (billed per second while a session is active) | about USD 0.001 |
| AgentCore Gateway, Memory | 0 | fractions of a cent |
| Claude (Haiku + Sonnet) and the guardrail | 0 | about USD 0.05-0.10 |
