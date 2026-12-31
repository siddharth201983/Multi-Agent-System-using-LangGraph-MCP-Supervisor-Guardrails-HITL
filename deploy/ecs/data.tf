# State lives outside the containers: RDS (checkpoints + runs), SQS (jobs),
# Secrets Manager (the tool API keys; the DB password is managed by RDS).

resource "aws_db_subnet_group" "main" {
  name       = local.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "main" {
  identifier     = local.name
  engine         = "postgres"
  engine_version = "17"
  instance_class = "db.t4g.micro"

  allocated_storage = 20
  storage_type      = "gp3"
  storage_encrypted = true

  db_name  = "tripmate"
  username = "tripmate"
  # RDS creates the password and keeps it in Secrets Manager: it never
  # appears in Terraform, the state file or the task definition.
  manage_master_user_password = true

  multi_az               = var.ha # a standby in the second AZ with automatic failover
  db_subnet_group_name   = aws_db_subnet_group.main.name
  vpc_security_group_ids = [aws_security_group.db.id]
  publicly_accessible    = false

  backup_retention_period    = 1
  auto_minor_version_upgrade = true
  apply_immediately          = true

  # A test stack: `terraform destroy` must be able to delete it outright.
  deletion_protection = false
  skip_final_snapshot = true
}

# ---- the job queue between the API and the worker ----
resource "aws_sqs_queue" "jobs_dlq" {
  name                      = "${local.name}-jobs-dlq"
  message_retention_seconds = 1209600 # 14 days to look at what failed
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "jobs" {
  name                       = "${local.name}-jobs"
  visibility_timeout_seconds = 1200 # longer than any run (15 min), so a job isn't handed out twice
  message_retention_seconds  = 86400
  receive_wait_time_seconds  = 20 # long polling
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.jobs_dlq.arn
    maxReceiveCount     = 3 # a job that crashes a worker three times stops looping
  })
}

# ---- tool API keys (worker only) ----
resource "aws_secretsmanager_secret" "tool_keys" {
  name                    = "${local.name}/tool-api-keys"
  description             = "TripMate tool API keys (Tavily, AviationStack, OpenWeatherMap)"
  recovery_window_in_days = 0 # a test stack: delete at once on destroy
}

resource "aws_secretsmanager_secret_version" "tool_keys" {
  secret_id = aws_secretsmanager_secret.tool_keys.id
  # Write-only: sent to Secrets Manager, never stored in the plan or state.
  secret_string_wo = jsonencode({
    TAVILY_API_KEY         = var.tavily_api_key
    AVIATION_STACK_API_KEY = var.aviationstack_api_key
    OPENWEATHER_API_KEY    = var.openweather_api_key
  })
  secret_string_wo_version = var.api_keys_version
}
