output "app_url" {
  description = "Open this in a browser (live a few minutes after apply)"
  value       = "https://${aws_cloudfront_distribution.web.domain_name}/"
}

output "ecr_repository_url" {
  value = aws_ecr_repository.agent.repository_url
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

output "agent_runtime_arn" {
  value = aws_bedrockagentcore_agent_runtime.tripmate.agent_runtime_arn
}

output "agent_runtime_id" {
  value = aws_bedrockagentcore_agent_runtime.tripmate.agent_runtime_id
}

output "agent_runtime_version" {
  value = aws_bedrockagentcore_agent_runtime.tripmate.agent_runtime_version
}

output "agent_endpoint" {
  value = aws_bedrockagentcore_agent_runtime_endpoint.prod.name
}

output "gateway_url" {
  value = aws_bedrockagentcore_gateway.tools.gateway_url
}

output "memory_id" {
  value = aws_bedrockagentcore_memory.checkpoints.id
}

output "runs_table" {
  value = aws_dynamodb_table.runs.name
}

output "guardrail" {
  value = "${module.guardrail.id} version ${module.guardrail.version}"
}

output "bff_function" {
  value = aws_lambda_function.bff.function_name
}

output "agent_log_group_prefix" {
  description = "AgentCore writes the agent's logs here (one group per endpoint)"
  value       = "/aws/bedrock-agentcore/runtimes/${aws_bedrockagentcore_agent_runtime.tripmate.agent_runtime_id}"
}
