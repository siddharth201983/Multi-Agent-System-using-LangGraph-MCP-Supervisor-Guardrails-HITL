# Plan B: TripMate on Amazon Bedrock AgentCore.
#
#   browser -> CloudFront (+ WAF) -> S3 (UI)          static files
#                                 -> API Gateway      /v1/* (Cognito JWT authorizer)
#                                    -> BFF Lambda    quota, owner check, DynamoDB
#                                       -> AgentCore Runtime (one microVM per run)
#                                          -> Bedrock (Claude, Guardrails)
#                                          -> AgentCore Memory (checkpoints)
#                                          -> AgentCore Gateway -> Tavily, AviationStack, OpenWeatherMap
#                                             (API keys from AgentCore Identity)
#
# Files: ecr.tf, iam.tf, agentcore.tf, gateway.tf, bff.tf, web.tf, outputs.tf.
# Deploy, test and destroy: RUNBOOK.md.

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

resource "random_id" "suffix" {
  byte_length = 3
}

locals {
  suffix  = random_id.suffix.hex
  name    = "tripmate-${local.suffix}" # for names that allow hyphens
  name_u  = "tripmate_${local.suffix}" # AgentCore runtime and memory names allow only letters, digits and _
  account = data.aws_caller_identity.current.account_id
  region  = data.aws_region.current.region

  repo_root = "${path.module}/../.."

  # The Cognito login domain is predictable from its prefix. Computing it here
  # (not from the module) breaks a cycle: CSP -> Cognito -> CloudFront -> CSP.
  cognito_domain = "${local.name}.auth.${local.region}.amazoncognito.com"

  # Claude is called through US cross-region inference profiles; the model
  # ARNs are allowed only when reached through those profiles (iam.tf).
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
