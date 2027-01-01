# Plan A: TripMate on Amazon ECS Fargate (the classic container design).
#
#   browser -> CloudFront (+ WAF) -> VPC origin -> internal ALB (private subnets)
#              -> API service (FastAPI: UI, sign-in check, quotas, runs in RDS)
#                 -> SQS queue -> worker service (the LangGraph graph + MCP servers)
#                    -> LLM gateway (LiteLLM, private Cloud Map name) -> Bedrock (Claude)
#                    -> Bedrock Guardrails through a VPC endpoint
#                    -> RDS PostgreSQL (checkpoints + runs)
#                    -> Tavily, AviationStack, OpenWeatherMap through the NAT gateway
#
# Nothing is reachable from the internet except CloudFront: the ALB is
# internal and only accepts CloudFront's origin-facing addresses.
#
# Files: network.tf, data.tf, ecs.tf, gateway.tf, edge.tf, iam.tf, ecr.tf,
# monitoring.tf, outputs.tf. Deploy, test and destroy: RUNBOOK.md.

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

data "aws_availability_zones" "available" {
  state = "available"
}

resource "random_id" "suffix" {
  byte_length = 3
}

locals {
  suffix  = random_id.suffix.hex
  name    = "tripmate-a-${local.suffix}"
  account = data.aws_caller_identity.current.account_id
  region  = data.aws_region.current.region
  azs     = slice(data.aws_availability_zones.available.names, 0, 2) # an ALB needs two AZs, even at test size

  tasks_per_service = var.ha ? 2 : 1

  profile_arns = [
    "arn:aws:bedrock:${local.region}:${local.account}:inference-profile/${var.fast_model}",
    "arn:aws:bedrock:${local.region}:${local.account}:inference-profile/${var.smart_model}",
  ]
  model_arns = [
    "arn:aws:bedrock:*::foundation-model/${trimprefix(var.fast_model, "us.")}",
    "arn:aws:bedrock:*::foundation-model/${trimprefix(var.smart_model, "us.")}",
  ]
}

module "guardrail" {
  source = "../modules/guardrail"
  name   = local.name
}

module "cognito" {
  source        = "../modules/cognito"
  name          = local.name
  domain_prefix = local.name
  callback_url  = "https://${aws_cloudfront_distribution.web.domain_name}/"
}
