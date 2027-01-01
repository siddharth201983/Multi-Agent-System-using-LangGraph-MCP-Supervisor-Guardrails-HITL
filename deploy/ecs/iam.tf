# Roles, each with only what it uses:
#   execution  ECS itself for the API and worker: pull the image, write logs, read their secrets
#   gateway_execution / oneoff_execution  the same for the gateway and the one-off tasks, each
#              reading only the secrets its containers use
#   api        the API tasks: put jobs on the queue (no Bedrock, no tools)
#   worker     the worker tasks: the guardrail, take jobs off the queue
#   gateway    the LLM gateway: the ONLY role that may invoke models
#   evals      the one-off eval job: the guardrail (models go through the gateway)
# The gateway admin task needs no AWS permissions at all.

data "aws_iam_policy_document" "ecs_tasks_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account]
    }
  }
}

# ---------------- execution role ----------------
resource "aws_iam_role" "execution" {
  name               = "${local.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_trust.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "execution_secrets" {
  statement {
    sid     = "InjectSecrets"
    actions = ["secretsmanager:GetSecretValue"]
    resources = [
      aws_db_instance.main.master_user_secret[0].secret_arn,
      aws_secretsmanager_secret.tool_keys.arn,
      aws_secretsmanager_secret.gateway_keys.arn,
    ]
  }
}

resource "aws_iam_role_policy" "execution_secrets" {
  name   = "tripmate-secrets"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution_secrets.json
}

# ---------------- API task role ----------------
resource "aws_iam_role" "api" {
  name               = "${local.name}-api"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_trust.json
}

data "aws_iam_policy_document" "api" {
  statement {
    sid       = "QueueJobs"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.jobs.arn]
  }
}

resource "aws_iam_role_policy" "api" {
  name   = "tripmate-api"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api.json
}

# ---------------- worker task role ----------------
resource "aws_iam_role" "worker" {
  name               = "${local.name}-worker"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_trust.json
}

data "aws_iam_policy_document" "worker" {
  statement {
    sid       = "Guardrail"
    actions   = ["bedrock:ApplyGuardrail"]
    resources = [module.guardrail.arn]
  }
  statement {
    sid       = "TakeJobs"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.jobs.arn]
  }
}

resource "aws_iam_role_policy" "worker" {
  name   = "tripmate-worker"
  role   = aws_iam_role.worker.id
  policy = data.aws_iam_policy_document.worker.json
}

# ---------------- LLM gateway task role: the only door to the models ----------------
resource "aws_iam_role" "gateway" {
  name               = "${local.name}-gateway"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_trust.json
}

data "aws_iam_policy_document" "gateway" {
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
}

resource "aws_iam_role_policy" "gateway" {
  name   = "tripmate-gateway"
  role   = aws_iam_role.gateway.id
  policy = data.aws_iam_policy_document.gateway.json
}

# ---------------- eval job task role ----------------
resource "aws_iam_role" "evals" {
  name               = "${local.name}-evals"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_trust.json
}

data "aws_iam_policy_document" "evals" {
  statement {
    sid       = "Guardrail"
    actions   = ["bedrock:ApplyGuardrail"]
    resources = [module.guardrail.arn]
  }
}

resource "aws_iam_role_policy" "evals" {
  name   = "tripmate-evals"
  role   = aws_iam_role.evals.id
  policy = data.aws_iam_policy_document.evals.json
}

# ---------------- execution roles for the gateway and the one-off tasks ----------------
# ECS reads secrets with the execution role, so each gets its own role with only
# the secrets its containers use.
resource "aws_iam_role" "gateway_execution" {
  name               = "${local.name}-gateway-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_trust.json
}

resource "aws_iam_role_policy_attachment" "gateway_execution" {
  role       = aws_iam_role.gateway_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "gateway_execution_secrets" {
  statement {
    sid     = "InjectSecrets"
    actions = ["secretsmanager:GetSecretValue"]
    resources = [
      aws_db_instance.main.master_user_secret[0].secret_arn, # for db-init only
      aws_secretsmanager_secret.gateway_keys.arn,
    ]
  }
}

resource "aws_iam_role_policy" "gateway_execution_secrets" {
  name   = "tripmate-gateway-secrets"
  role   = aws_iam_role.gateway_execution.id
  policy = data.aws_iam_policy_document.gateway_execution_secrets.json
}

# The gateway admin and the eval job: never the database master secret.
resource "aws_iam_role" "oneoff_execution" {
  name               = "${local.name}-oneoff-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_trust.json
}

resource "aws_iam_role_policy_attachment" "oneoff_execution" {
  role       = aws_iam_role.oneoff_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "oneoff_execution_secrets" {
  statement {
    sid     = "InjectSecrets"
    actions = ["secretsmanager:GetSecretValue"]
    resources = [
      aws_secretsmanager_secret.gateway_keys.arn,
      aws_secretsmanager_secret.tool_keys.arn, # the eval job's end-to-end suite calls the tools
    ]
  }
}

resource "aws_iam_role_policy" "oneoff_execution_secrets" {
  name   = "tripmate-oneoff-secrets"
  role   = aws_iam_role.oneoff_execution.id
  policy = data.aws_iam_policy_document.oneoff_execution_secrets.json
}
