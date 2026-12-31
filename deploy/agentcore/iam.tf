# Three roles, each with only what it uses (least privilege):
#   runtime  the agent: Claude, the guardrail, Memory, the Gateway, the runs table
#   gateway  AgentCore Gateway: read its three API keys from AgentCore Identity
#   bff      the Lambda: the runs table, and invoking the agent

data "aws_iam_policy_document" "agentcore_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }
    # Only AgentCore resources in this account may assume it (confused deputy).
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:bedrock-agentcore:${local.region}:${local.account}:*"]
    }
  }
}

# ---------------- runtime (the agent) ----------------
resource "aws_iam_role" "runtime" {
  name               = "${local.name}-runtime"
  assume_role_policy = data.aws_iam_policy_document.agentcore_trust.json
}

data "aws_iam_policy_document" "runtime" {
  statement {
    sid       = "PullImage"
    actions   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    resources = [aws_ecr_repository.agent.arn]
  }
  statement {
    sid       = "EcrToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid       = "LogGroups"
    actions   = ["logs:DescribeLogStreams", "logs:CreateLogGroup"]
    resources = ["arn:aws:logs:${local.region}:${local.account}:log-group:/aws/bedrock-agentcore/runtimes/*"]
  }
  statement {
    sid       = "DescribeLogGroups"
    actions   = ["logs:DescribeLogGroups"]
    resources = ["arn:aws:logs:${local.region}:${local.account}:log-group:*"]
  }
  statement {
    sid       = "WriteLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:${local.region}:${local.account}:log-group:/aws/bedrock-agentcore/runtimes/*:log-stream:*"]
  }
  statement {
    sid       = "Traces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets"]
    resources = ["*"]
  }
  statement {
    sid       = "Metrics"
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["bedrock-agentcore"]
    }
  }
  statement {
    sid = "WorkloadToken"
    actions = [
      "bedrock-agentcore:GetWorkloadAccessToken",
      "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
      "bedrock-agentcore:GetWorkloadAccessTokenForUserId",
    ]
    resources = [
      "arn:aws:bedrock-agentcore:${local.region}:${local.account}:workload-identity-directory/default",
      "arn:aws:bedrock-agentcore:${local.region}:${local.account}:workload-identity-directory/default/workload-identity/${local.name_u}-*",
    ]
  }
  statement {
    sid       = "InvokeThroughProfiles"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = local.profile_arns
  }
  statement {
    sid       = "ModelsOnlyViaThoseProfiles"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = local.model_arns
    condition {
      test     = "StringEquals"
      variable = "bedrock:InferenceProfileArn"
      values   = local.profile_arns
    }
  }
  statement {
    sid       = "Guardrail"
    actions   = ["bedrock:ApplyGuardrail"]
    resources = [module.guardrail.arn]
  }
  statement {
    sid = "Checkpoints"
    actions = [
      "bedrock-agentcore:CreateEvent",
      "bedrock-agentcore:GetEvent",
      "bedrock-agentcore:ListEvents",
      "bedrock-agentcore:DeleteEvent",
      "bedrock-agentcore:ListSessions",
    ]
    resources = [aws_bedrockagentcore_memory.checkpoints.arn]
  }
  statement {
    sid       = "Tools"
    actions   = ["bedrock-agentcore:InvokeGateway"]
    resources = [aws_bedrockagentcore_gateway.tools.gateway_arn]
  }
  statement {
    sid       = "Runs"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query", "dynamodb:DescribeTable"]
    resources = [aws_dynamodb_table.runs.arn, "${aws_dynamodb_table.runs.arn}/index/*"]
  }
}

resource "aws_iam_role_policy" "runtime" {
  name   = "tripmate-agent"
  role   = aws_iam_role.runtime.id
  policy = data.aws_iam_policy_document.runtime.json
}

# ---------------- gateway ----------------
resource "aws_iam_role" "gateway" {
  name               = "${local.name}-gateway"
  assume_role_policy = data.aws_iam_policy_document.agentcore_trust.json
}

locals {
  api_key_providers = [
    aws_bedrockagentcore_api_key_credential_provider.tavily,
    aws_bedrockagentcore_api_key_credential_provider.aviationstack,
    aws_bedrockagentcore_api_key_credential_provider.openweather,
  ]
  gateway_workload = "arn:aws:bedrock-agentcore:${local.region}:${local.account}:workload-identity-directory/default/workload-identity/${local.name}-tools-*"
}

data "aws_iam_policy_document" "gateway" {
  statement {
    sid     = "WorkloadToken"
    actions = ["bedrock-agentcore:GetWorkloadAccessToken"]
    resources = [
      "arn:aws:bedrock-agentcore:${local.region}:${local.account}:workload-identity-directory/default",
      local.gateway_workload,
    ]
  }
  statement {
    sid     = "ApiKeys"
    actions = ["bedrock-agentcore:GetResourceApiKey"]
    resources = concat(
      [
        "arn:aws:bedrock-agentcore:${local.region}:${local.account}:workload-identity-directory/default",
        local.gateway_workload,
        "arn:aws:bedrock-agentcore:${local.region}:${local.account}:token-vault/default",
      ],
      [for p in local.api_key_providers : "arn:aws:bedrock-agentcore:${local.region}:${local.account}:token-vault/default/apikeycredentialprovider/${p.name}"],
    )
  }
  statement {
    sid       = "ApiKeySecrets"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [for p in local.api_key_providers : p.api_key_secret_arn[0].secret_arn]
  }
}

resource "aws_iam_role_policy" "gateway" {
  name   = "tripmate-gateway"
  role   = aws_iam_role.gateway.id
  policy = data.aws_iam_policy_document.gateway.json
}

# ---------------- BFF Lambda ----------------
data "aws_iam_policy_document" "lambda_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "bff" {
  name               = "${local.name}-bff"
  assume_role_policy = data.aws_iam_policy_document.lambda_trust.json
}

resource "aws_iam_role_policy_attachment" "bff_logs" {
  role       = aws_iam_role.bff.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "bff" {
  statement {
    sid       = "Runs"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.runs.arn, "${aws_dynamodb_table.runs.arn}/index/*"]
  }
  statement {
    sid     = "InvokeAgent"
    actions = ["bedrock-agentcore:InvokeAgentRuntime"]
    resources = [
      aws_bedrockagentcore_agent_runtime.tripmate.agent_runtime_arn,
      "${aws_bedrockagentcore_agent_runtime.tripmate.agent_runtime_arn}/*",
    ]
  }
}

resource "aws_iam_role_policy" "bff" {
  name   = "tripmate-bff"
  role   = aws_iam_role.bff.id
  policy = data.aws_iam_policy_document.bff.json
}
