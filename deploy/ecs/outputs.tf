output "app_url" {
  description = "Open this in a browser (live a few minutes after apply)"
  value       = "https://${aws_cloudfront_distribution.web.domain_name}/"
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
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
