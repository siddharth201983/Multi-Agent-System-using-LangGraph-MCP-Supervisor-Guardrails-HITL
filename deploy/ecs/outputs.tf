output "app_url" {
  description = "Open this in a browser (live a few minutes after apply)"
  value       = "https://${aws_cloudfront_distribution.web.domain_name}/"
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "gateway_ecr_repository_url" {
  value = aws_ecr_repository.gateway.repository_url
}

output "cluster" {
  value = aws_ecs_cluster.main.name
}

output "user_pool_id" {
  value = module.cognito.user_pool_id
}

output "cognito_client_id" {
  value = module.cognito.client_id
}

output "cognito_domain" {
  value = module.cognito.domain
}

output "db_endpoint" {
  description = "Private: reachable only from the tasks"
  value       = aws_db_instance.main.address
}

output "jobs_queue_url" {
  value = aws_sqs_queue.jobs.url
}

output "guardrail" {
  value = "${module.guardrail.id} version ${module.guardrail.version}"
}

output "api_log_group" {
  value = aws_cloudwatch_log_group.api.name
}

output "worker_log_group" {
  value = aws_cloudwatch_log_group.worker.name
}

output "size" {
  value = var.ha ? "ha: 2 NAT, Multi-AZ RDS, 2 tasks per service" : "test: 1 NAT, single-AZ RDS, 1 task per service"
}

# ---- for `aws ecs run-task` (RUNBOOK.md): the one-off tasks run in the private subnets ----
output "gateway_url" {
  description = "Private: reachable only from the worker security group"
  value       = local.gateway_url
}

output "private_subnets" {
  value = join(",", aws_subnet.private[*].id)
}

output "worker_security_group" {
  description = "For the one-off tasks (gateway admin, eval job): the only group the gateway admits"
  value       = aws_security_group.worker.id
}

output "gateway_admin_task" {
  value = aws_ecs_task_definition.gateway_admin.family
}

output "evals_task" {
  value = aws_ecs_task_definition.evals.family
}

output "gateway_log_group" {
  value = aws_cloudwatch_log_group.gateway.name
}

output "gateway_admin_log_group" {
  value = aws_cloudwatch_log_group.gateway_admin.name
}

output "evals_log_group" {
  value = aws_cloudwatch_log_group.evals.name
}
