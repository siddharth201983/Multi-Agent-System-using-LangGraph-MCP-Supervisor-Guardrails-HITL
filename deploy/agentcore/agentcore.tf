# AgentCore Memory (checkpoints), the Runtime (the agent) and its pinned endpoint.

resource "aws_bedrockagentcore_memory" "checkpoints" {
  name                  = "${local.name_u}_checkpoints"
  description           = "LangGraph checkpoints of paused TripMate runs"
  event_expiry_duration = 7 # days; a draft waiting longer than this is gone
}

resource "aws_bedrockagentcore_agent_runtime" "tripmate" {
  agent_runtime_name = local.name_u
  description        = "TripMate multi-agent travel planner (LangGraph)"
  role_arn           = aws_iam_role.runtime.arn

  agent_runtime_artifact {
    container_configuration {
      container_uri = "${aws_ecr_repository.agent.repository_url}:${var.image_tag}"
    }
  }

  network_configuration {
    network_mode = "PUBLIC" # outbound only; callers still need IAM (SigV4) to invoke it
  }

  protocol_configuration {
    server_protocol = "HTTP" # POST /invocations + GET /ping on 8080
  }

  lifecycle_configuration {
    idle_runtime_session_timeout = 900   # 15 idle minutes, then the microVM is recycled
    max_lifetime                 = 28800 # 8 hours
  }

  environment_variables = {
    APP_ENV                   = "prod"
    TRIPMATE_AWS_REGION       = local.region
    TRIPMATE_FAST_MODEL       = var.fast_model
    TRIPMATE_SMART_MODEL      = var.smart_model
    BEDROCK_GUARDRAIL_ID      = module.guardrail.id
    BEDROCK_GUARDRAIL_VERSION = module.guardrail.version
    CHECKPOINTER              = "agentcore"
    AGENTCORE_MEMORY_ID       = aws_bedrockagentcore_memory.checkpoints.id
    RUN_STORE                 = "dynamodb"
    RUNS_TABLE                = aws_dynamodb_table.runs.name
    EXECUTOR                  = "inline" # each session is its own microVM
    MAX_CONCURRENT_RUNS       = "2"
    TOOLS_BACKEND             = "gateway"
    GATEWAY_URL               = endswith(aws_bedrockagentcore_gateway.tools.gateway_url, "/mcp") ? aws_bedrockagentcore_gateway.tools.gateway_url : "${trimsuffix(aws_bedrockagentcore_gateway.tools.gateway_url, "/")}/mcp"
    # Sign-in happens at API Gateway; prod settings still require these.
    AUTH_MODE            = "cognito"
    COGNITO_USER_POOL_ID = module.cognito.user_pool_id
    COGNITO_CLIENT_ID    = module.cognito.client_id
    LOG_FORMAT           = "json"
  }

  depends_on = [aws_iam_role_policy.runtime]
}

# Never point callers at DEFAULT: it always follows the newest version. "prod"
# is pinned to a version, so a rollback is "point prod at the previous one".
resource "aws_bedrockagentcore_agent_runtime_endpoint" "prod" {
  agent_runtime_id      = aws_bedrockagentcore_agent_runtime.tripmate.agent_runtime_id
  name                  = "prod"
  agent_runtime_version = aws_bedrockagentcore_agent_runtime.tripmate.agent_runtime_version
  description           = "Pinned TripMate version"
}
