# The private LLM gateway (LiteLLM): the only component allowed to invoke models.
# Design: docs/design/2027-01-01-llm-gateway-design.md.
#
#   worker / eval job --virtual key--> litellm.<namespace>:4000 (Cloud Map, private)
#                                       --> Bedrock through the interface endpoint
#                                       --> RDS (schema "litellm": keys, budgets, spend)
#
# Not behind the ALB: the ALB is CloudFront's origin, the public door. The
# gateway's security group admits only the worker security group (worker, eval
# job, gateway admin), not the API tasks.
#
# Database: LiteLLM connects as its own role, "litellm", which can create tables
# in schema "litellm" and cannot read the app's tables. An init container in the
# gateway's task (db-init, on the app image) creates or refreshes that role with
# the master credentials; the gateway container never receives them.

locals {
  gateway_image = "${aws_ecr_repository.gateway.repository_url}:${var.gateway_image_tag}"
  gateway_url   = "http://litellm.${aws_service_discovery_private_dns_namespace.internal.name}:4000"

  # One JSON secret holds the master key, one virtual key per consumer and the
  # password of LiteLLM's database role; each container gets only its fields.
  gateway_secret = aws_secretsmanager_secret.gateway_keys.arn

  # Where LiteLLM's database is; both gateway containers use it (with different users).
  gateway_db_env = [
    { name = "DB_HOST", value = aws_db_instance.main.address },
    { name = "DB_PORT", value = tostring(aws_db_instance.main.port) },
    { name = "DB_NAME", value = aws_db_instance.main.db_name },
    { name = "DB_SSLMODE", value = "require" }, # RDS PostgreSQL 15+ refuses plain connections
  ]

  # What the worker and the eval job set to reach Claude through the gateway.
  gateway_client_env = [
    { name = "LLM_BACKEND", value = "gateway" },
    { name = "LLM_GATEWAY_URL", value = local.gateway_url },
    { name = "TRIPMATE_FAST_MODEL", value = "fast" },
    { name = "TRIPMATE_SMART_MODEL", value = "smart" },
    # Longer than one gateway attempt (80 s) plus its fallback.
    { name = "LLM_TIMEOUT_S", value = "180" },
  ]
}

# ---------------- keys (never in the plan or the state) ----------------
# Ephemeral values are made fresh on every run, but a write-only argument is
# only sent when its version changes: the stored keys stay put until
# gateway_keys_version is bumped (then run the bootstrap task again).
ephemeral "random_password" "master" {
  length  = 40
  special = false
}

ephemeral "random_password" "worker" {
  length  = 40
  special = false
}

ephemeral "random_password" "evals" {
  length  = 40
  special = false
}

ephemeral "random_password" "db" {
  length  = 40
  special = false
}

resource "aws_secretsmanager_secret" "gateway_keys" {
  name                    = "${local.name}/llm-gateway-keys"
  description             = "LLM gateway: master key, consumers' virtual keys, its database role's password"
  recovery_window_in_days = 0 # a test stack: delete at once on destroy
}

resource "aws_secretsmanager_secret_version" "gateway_keys" {
  secret_id = aws_secretsmanager_secret.gateway_keys.id
  secret_string_wo = jsonencode({
    master = "sk-${ephemeral.random_password.master.result}"
    worker = "sk-${ephemeral.random_password.worker.result}"
    evals  = "sk-${ephemeral.random_password.evals.result}"
    db     = ephemeral.random_password.db.result
  })
  secret_string_wo_version = var.gateway_keys_version
}

# ---------------- service discovery ----------------
resource "aws_service_discovery_private_dns_namespace" "internal" {
  name        = "${local.name}.internal"
  description = "Private DNS for service-to-service calls inside the VPC"
  vpc         = aws_vpc.main.id
}

resource "aws_service_discovery_service" "litellm" {
  name          = "litellm"
  force_destroy = true # `terraform destroy` needn't wait for ECS to deregister the tasks

  dns_config {
    namespace_id   = aws_service_discovery_private_dns_namespace.internal.id
    routing_policy = "MULTIVALUE"

    dns_records {
      ttl  = 10
      type = "A"
    }
  }

  # ECS reports task health, so only healthy gateway tasks are returned.
  health_check_custom_config {}
}

# ---------------- logs ----------------
resource "aws_cloudwatch_log_group" "gateway" {
  name              = "/ecs/${local.name}/gateway"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "gateway_admin" {
  name              = "/ecs/${local.name}/gateway-admin"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "evals" {
  name              = "/ecs/${local.name}/evals"
  retention_in_days = var.log_retention_days
}

# ---------------- the gateway service ----------------
resource "aws_ecs_task_definition" "gateway" {
  family                   = "${local.name}-gateway"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.gateway_execution.arn
  task_role_arn            = aws_iam_role.gateway.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([
    {
      # Runs first, with the master credentials, then exits: creates or refreshes
      # LiteLLM's own role and schema (tripmate/gateway_admin.py db-setup).
      name        = "db-init"
      image       = local.image
      essential   = false
      command     = ["python", "-m", "tripmate.gateway_admin", "db-setup"]
      environment = local.gateway_db_env
      secrets = [
        { name = "DB_USER", valueFrom = "${aws_db_instance.main.master_user_secret[0].secret_arn}:username::" },
        { name = "DB_PASSWORD", valueFrom = "${aws_db_instance.main.master_user_secret[0].secret_arn}:password::" },
        { name = "LITELLM_DB_PASSWORD", valueFrom = "${local.gateway_secret}:db::" },
      ]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.gateway.name
          "awslogs-region"        = local.region
          "awslogs-stream-prefix" = "db-init"
        }
      }
    },
    {
      name         = "gateway"
      image        = local.gateway_image
      essential    = true
      dependsOn    = [{ containerName = "db-init", condition = "SUCCESS" }]
      portMappings = [{ containerPort = 4000, protocol = "tcp" }]
      environment  = concat(local.gateway_db_env, [{ name = "AWS_REGION", value = local.region }, { name = "DB_USER", value = "litellm" }])
      secrets = [
        { name = "DB_PASSWORD", valueFrom = "${local.gateway_secret}:db::" },
        { name = "LITELLM_MASTER_KEY", valueFrom = "${local.gateway_secret}:master::" },
      ]
      healthCheck = {
        command     = ["CMD", "/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4000/health/liveliness', timeout=3)"]
        interval    = 15
        timeout     = 5
        retries     = 3
        startPeriod = 300 # the maximum: the first start runs 233 database migrations on 0.5 vCPU
      }
      stopTimeout = 30
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.gateway.name
          "awslogs-region"        = local.region
          "awslogs-stream-prefix" = "gateway"
        }
      }
    },
  ])
}

resource "aws_ecs_service" "gateway" {
  name                               = "gateway"
  cluster                            = aws_ecs_cluster.main.id
  task_definition                    = aws_ecs_task_definition.gateway.arn
  desired_count                      = local.tasks_per_service
  launch_type                        = "FARGATE"
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.gateway.id]
    assign_public_ip = false
  }

  service_registries {
    registry_arn = aws_service_discovery_service.litellm.arn
  }

  depends_on = [aws_iam_role_policy.gateway, aws_iam_role_policy.gateway_execution_secrets, aws_secretsmanager_secret_version.gateway_keys]
}

# ---------------- one-off tasks (run with `aws ecs run-task`, see RUNBOOK.md) ----------------
# Registers the consumers' virtual keys with their budgets. Safe to re-run.
resource "aws_ecs_task_definition" "gateway_admin" {
  family                   = "${local.name}-gateway-admin"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.oneoff_execution.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name      = "gateway-admin"
    image     = local.image
    essential = true
    command   = ["python", "-m", "tripmate.gateway_admin", "bootstrap"]
    environment = [
      { name = "LLM_GATEWAY_URL", value = local.gateway_url },
      { name = "GATEWAY_WORKER_BUDGET_USD", value = tostring(var.worker_budget_usd) },
      { name = "GATEWAY_WORKER_TPM", value = tostring(var.worker_tpm) },
      { name = "GATEWAY_WORKER_RPM", value = tostring(var.worker_rpm) },
      { name = "GATEWAY_EVALS_BUDGET_USD", value = tostring(var.evals_budget_usd) },
      { name = "GATEWAY_EVALS_TPM", value = tostring(var.evals_tpm) },
      { name = "GATEWAY_EVALS_RPM", value = tostring(var.evals_rpm) },
    ]
    secrets = [
      { name = "LLM_GATEWAY_MASTER_KEY", valueFrom = "${local.gateway_secret}:master::" },
      { name = "LLM_GATEWAY_WORKER_KEY", valueFrom = "${local.gateway_secret}:worker::" },
      { name = "LLM_GATEWAY_EVALS_KEY", valueFrom = "${local.gateway_secret}:evals::" },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.gateway_admin.name
        "awslogs-region"        = local.region
        "awslogs-stream-prefix" = "admin"
      }
    }
  }])
}

# The eval harness as a second gateway consumer, with its own key and budget.
resource "aws_ecs_task_definition" "evals" {
  family                   = "${local.name}-evals"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 1024
  memory                   = 2048
  execution_role_arn       = aws_iam_role.oneoff_execution.arn
  task_role_arn            = aws_iam_role.evals.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name      = "evals"
    image     = local.image
    essential = true
    command   = ["python", "-m", "evals.run_evals", "--suite", "all"]
    environment = concat(local.gateway_client_env, [
      { name = "TRIPMATE_AWS_REGION", value = local.region },
      { name = "BEDROCK_GUARDRAIL_ID", value = module.guardrail.id },
      { name = "BEDROCK_GUARDRAIL_VERSION", value = module.guardrail.version },
      { name = "TOOLS_BACKEND", value = "local" },
      { name = "LOG_FORMAT", value = "json" },
    ])
    secrets = concat(local.tool_keys, [
      { name = "LLM_GATEWAY_KEY", valueFrom = "${local.gateway_secret}:evals::" },
    ])
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.evals.name
        "awslogs-region"        = local.region
        "awslogs-stream-prefix" = "evals"
      }
    }
  }])
}
