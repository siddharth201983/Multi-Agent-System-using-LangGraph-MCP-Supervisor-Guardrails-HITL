# ECS Fargate (ARM64/Graviton): the API service behind the ALB, and the worker
# service that takes jobs from SQS. One image, two commands. The LLM gateway
# service and the one-off tasks are in gateway.tf.

resource "aws_ecs_cluster" "main" {
  name = local.name
  setting {
    name  = "containerInsights"
    value = "disabled" # extra cost; turn on for a longer-lived stack
  }
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/ecs/${local.name}/api"
  retention_in_days = var.log_retention_days
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/ecs/${local.name}/worker"
  retention_in_days = var.log_retention_days
}

locals {
  image = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"

  # Settings shared by both services (validated at start-up by tripmate/settings.py).
  common_env = [
    { name = "APP_ENV", value = "prod" },
    { name = "TRIPMATE_AWS_REGION", value = local.region },
    { name = "TRIPMATE_FAST_MODEL", value = var.fast_model },
    { name = "TRIPMATE_SMART_MODEL", value = var.smart_model },
    { name = "BEDROCK_GUARDRAIL_ID", value = module.guardrail.id },
    { name = "BEDROCK_GUARDRAIL_VERSION", value = module.guardrail.version },
    { name = "CHECKPOINTER", value = "postgres" },
    { name = "RUN_STORE", value = "postgres" },
    { name = "DB_HOST", value = aws_db_instance.main.address },
    { name = "DB_PORT", value = tostring(aws_db_instance.main.port) },
    { name = "DB_NAME", value = aws_db_instance.main.db_name },
    { name = "DB_USER", value = aws_db_instance.main.username },
    { name = "DB_SSLMODE", value = "require" },
    { name = "EXECUTOR", value = "sqs" },
    { name = "SQS_QUEUE_URL", value = aws_sqs_queue.jobs.url },
    { name = "AUTH_MODE", value = "cognito" },
    { name = "COGNITO_USER_POOL_ID", value = module.cognito.user_pool_id },
    { name = "COGNITO_CLIENT_ID", value = module.cognito.client_id },
    { name = "COGNITO_DOMAIN", value = module.cognito.domain },
    { name = "TOOLS_BACKEND", value = "local" },
    { name = "QUOTA_RUNS_PER_DAY", value = tostring(var.quota_runs_per_day) },
    { name = "QUOTA_ACTIVE_RUNS", value = tostring(var.quota_active_runs) },
    { name = "LOG_FORMAT", value = "json" },
  ]

  # The worker calls Claude through the LLM gateway (gateway.tf): the aliases
  # replace the model IDs, and it has no Bedrock model permission of its own.
  worker_env = concat(
    [for e in local.common_env : e if !contains(["TRIPMATE_FAST_MODEL", "TRIPMATE_SMART_MODEL"], e.name)],
    local.gateway_client_env,
  )

  # ECS fetches these from Secrets Manager when a task starts.
  db_password        = [{ name = "DB_PASSWORD", valueFrom = "${aws_db_instance.main.master_user_secret[0].secret_arn}:password::" }]
  worker_gateway_key = [{ name = "LLM_GATEWAY_KEY", valueFrom = "${local.gateway_secret}:worker::" }]
  tool_keys = [
    for key in ["TAVILY_API_KEY", "AVIATION_STACK_API_KEY", "OPENWEATHER_API_KEY"] :
    { name = key, valueFrom = "${aws_secretsmanager_secret.tool_keys.arn}:${key}::" }
  ]
}

resource "aws_ecs_task_definition" "api" {
  family                   = "${local.name}-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.api.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name         = "api"
    image        = local.image
    essential    = true
    portMappings = [{ containerPort = 8000, protocol = "tcp" }]
    environment  = local.common_env
    secrets      = local.db_password
    stopTimeout  = 30
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.api.name
        "awslogs-region"        = local.region
        "awslogs-stream-prefix" = "api"
      }
    }
  }])
}

resource "aws_ecs_task_definition" "worker" {
  family                   = "${local.name}-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 1024 # the graph plus two stdio MCP servers
  memory                   = 2048
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.worker.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name        = "worker"
    image       = local.image
    essential   = true
    command     = ["python", "-m", "tripmate.worker"]
    environment = concat(local.worker_env, [{ name = "MAX_CONCURRENT_RUNS", value = "4" }])
    secrets     = concat(local.db_password, local.tool_keys, local.worker_gateway_key)
    stopTimeout = 120 # Fargate's maximum: lets in-flight runs finish on a deploy
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.worker.name
        "awslogs-region"        = local.region
        "awslogs-stream-prefix" = "worker"
      }
    }
  }])
}

resource "aws_ecs_service" "api" {
  name                              = "api"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.api.arn
  desired_count                     = local.tasks_per_service
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 60
  # Rolling deploys: new tasks must pass the ALB health check before old ones
  # stop, and a deploy that keeps failing rolls itself back.
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }

  depends_on = [aws_lb_listener.http, aws_iam_role_policy.api]
}

resource "aws_ecs_service" "worker" {
  name                               = "worker"
  cluster                            = aws_ecs_cluster.main.id
  task_definition                    = aws_ecs_task_definition.worker.arn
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
    security_groups  = [aws_security_group.worker.id]
    assign_public_ip = false
  }

  lifecycle {
    ignore_changes = [desired_count] # autoscaling owns it
  }

  depends_on = [aws_iam_role_policy.worker, aws_ecs_service.gateway]
}

# Scale the worker on QUEUE DEPTH, not CPU: a worker waiting on Claude uses
# almost no CPU, so CPU would say "idle" while the queue grows.
resource "aws_appautoscaling_target" "worker" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.worker.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = local.tasks_per_service
  max_capacity       = var.worker_max_tasks
}

resource "aws_appautoscaling_policy" "worker_queue_depth" {
  name               = "queue-depth"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.worker.service_namespace
  resource_id        = aws_appautoscaling_target.worker.resource_id
  scalable_dimension = aws_appautoscaling_target.worker.scalable_dimension

  target_tracking_scaling_policy_configuration {
    # Keep about 3 jobs waiting. (Refinement: backlog per task with metric
    # math, once Container Insights provides the running task count.)
    target_value       = 3
    scale_out_cooldown = 60
    scale_in_cooldown  = 300

    customized_metric_specification {
      namespace   = "AWS/SQS"
      metric_name = "ApproximateNumberOfMessagesVisible"
      statistic   = "Average"
      dimensions {
        name  = "QueueName"
        value = aws_sqs_queue.jobs.name
      }
    }
  }
}
