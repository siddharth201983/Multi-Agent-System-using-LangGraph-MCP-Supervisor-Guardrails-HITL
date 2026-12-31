# The thin API in front of the agent: DynamoDB (runs), the BFF Lambda and an
# API Gateway HTTP API with a Cognito JWT authorizer and throttling.

resource "aws_dynamodb_table" "runs" {
  name                        = "${local.name}-runs"
  billing_mode                = "PAY_PER_REQUEST" # pay per request: nothing to pay while idle
  hash_key                    = "pk"
  deletion_protection_enabled = false # a test stack

  attribute {
    name = "pk"
    type = "S"
  }
  attribute {
    name = "owner"
    type = "S"
  }
  attribute {
    name = "created_at"
    type = "N"
  }

  # A user's recent runs, for the "runs in progress" cap. status and
  # updated_at are projected because the count query filters on them.
  global_secondary_index {
    name = "owner-created-index"
    key_schema {
      attribute_name = "owner"
      key_type       = "HASH"
    }
    key_schema {
      attribute_name = "created_at"
      key_type       = "RANGE"
    }
    projection_type    = "INCLUDE"
    non_key_attributes = ["status", "updated_at"]
  }

  # Runs and daily quota counters delete themselves (expires_at, epoch seconds).
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

# ---- the Lambda ----
# Only three modules ship: no LangGraph, no web framework. boto3 comes with
# the Lambda Python runtime.
data "archive_file" "bff" {
  type        = "zip"
  output_path = "${path.module}/build/bff.zip"

  source {
    content  = "\"\"\"TripMate (the BFF subset).\"\"\"\n"
    filename = "tripmate/__init__.py"
  }
  source {
    content  = file("${local.repo_root}/tripmate/runs.py")
    filename = "tripmate/runs.py"
  }
  source {
    content  = file("${local.repo_root}/tripmate/logs.py")
    filename = "tripmate/logs.py"
  }
  source {
    content  = file("${local.repo_root}/tripmate/bff.py")
    filename = "tripmate/bff.py"
  }
}

# CloudFront sends this header to the API; the Lambda refuses requests
# without it, so nobody can call the execute-api URL directly and skip the WAF.
resource "random_password" "origin_verify" {
  length  = 40
  special = false
}

resource "aws_cloudwatch_log_group" "bff" {
  name              = "/aws/lambda/${local.name}-bff"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "bff" {
  function_name    = "${local.name}-bff"
  role             = aws_iam_role.bff.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "tripmate.bff.handler"
  filename         = data.archive_file.bff.output_path
  source_code_hash = data.archive_file.bff.output_base64sha256
  timeout          = 29 # API Gateway waits at most 30 s
  memory_size      = 256

  environment {
    variables = {
      RUNS_TABLE           = aws_dynamodb_table.runs.name
      AGENT_RUNTIME_ARN    = aws_bedrockagentcore_agent_runtime.tripmate.agent_runtime_arn
      AGENT_ENDPOINT       = aws_bedrockagentcore_agent_runtime_endpoint.prod.name
      QUOTA_RUNS_PER_DAY   = tostring(var.quota_runs_per_day)
      QUOTA_ACTIVE_RUNS    = tostring(var.quota_active_runs)
      ORIGIN_VERIFY_SECRET = random_password.origin_verify.result
      LOG_FORMAT           = "json"
    }
  }

  depends_on = [aws_cloudwatch_log_group.bff, aws_iam_role_policy_attachment.bff_logs]
}

# ---- API Gateway (HTTP API) ----
resource "aws_apigatewayv2_api" "http" {
  name          = "${local.name}-api"
  protocol_type = "HTTP"
  description   = "TripMate BFF (reached through CloudFront)"
}

# Verifies the Cognito access token before the Lambda runs: signature,
# issuer, expiry, and client_id (access tokens carry client_id, not aud).
resource "aws_apigatewayv2_authorizer" "cognito" {
  api_id           = aws_apigatewayv2_api.http.id
  name             = "cognito"
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]

  jwt_configuration {
    audience = [module.cognito.client_id]
    issuer   = module.cognito.issuer
  }
}

resource "aws_apigatewayv2_integration" "bff" {
  api_id                 = aws_apigatewayv2_api.http.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.bff.invoke_arn
  payload_format_version = "2.0"
  timeout_milliseconds   = 29000
}

resource "aws_apigatewayv2_route" "bff" {
  for_each = toset(["POST /v1/runs", "GET /v1/runs/{run_id}", "POST /v1/runs/{run_id}/approval"])

  api_id             = aws_apigatewayv2_api.http.id
  route_key          = each.value
  target             = "integrations/${aws_apigatewayv2_integration.bff.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/apigateway/${local.name}"
  retention_in_days = var.log_retention_days
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.http.id
  name        = "$default"
  auto_deploy = true

  # Throttling, on top of the per-user quotas in the Lambda.
  default_route_settings {
    throttling_burst_limit = 10
    throttling_rate_limit  = 5
  }

  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.api.arn
    format = jsonencode({
      requestId = "$context.requestId"
      ip        = "$context.identity.sourceIp"
      route     = "$context.routeKey"
      status    = "$context.status"
      latencyMs = "$context.responseLatency"
      authError = "$context.authorizer.error"
    })
  }
}

resource "aws_lambda_permission" "api" {
  statement_id  = "AllowApiGateway"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.bff.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.http.execution_arn}/*/*"
}
