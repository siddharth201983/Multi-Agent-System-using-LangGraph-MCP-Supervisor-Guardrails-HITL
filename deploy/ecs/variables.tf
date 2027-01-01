variable "region" {
  type    = string
  default = "us-east-1"
}

variable "ha" {
  type        = bool
  description = <<-EOT
    false (default): test size. One NAT gateway, single-AZ RDS, one task per service.
    true: the full design. A NAT per AZ, Multi-AZ RDS, two tasks per service spread over two AZs.
  EOT
  default     = false
}

variable "image_tag" {
  type        = string
  description = "Tag of the app image in ECR. Tags are immutable: use a new one (v1, v2, ...) for every build."
  default     = "v1"
}

variable "fast_model" {
  type    = string
  default = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
}

variable "smart_model" {
  type    = string
  default = "us.anthropic.claude-sonnet-4-6"
}

variable "quota_runs_per_day" {
  type    = number
  default = 20
}

variable "quota_active_runs" {
  type    = number
  default = 2
}

variable "worker_max_tasks" {
  type        = number
  description = "Upper bound for worker autoscaling on queue depth"
  default     = 4
}

variable "enable_waf" {
  type        = bool
  description = "AWS WAF on CloudFront (managed rules + a rate limit per IP). About USD 6/month, prorated."
  default     = true
}

variable "waf_rate_limit_per_5min" {
  type    = number
  default = 300
}

variable "enable_bedrock_endpoint" {
  type        = bool
  description = "A VPC interface endpoint so calls to Bedrock stay on the AWS network (about USD 0.01/hour per AZ)"
  default     = true
}

variable "alarm_email" {
  type        = string
  description = "Optional: an email address for the two alarms (confirm the subscription email)"
  default     = ""
}

variable "log_retention_days" {
  type    = number
  default = 3
}

# ---- API keys for the tools (worker only) ----
# Ephemeral + write-only: Terraform puts them in Secrets Manager and keeps
# them out of the plan and the state. Set them as TF_VAR_* environment
# variables (see RUNBOOK.md). To change a key later, bump api_keys_version.
variable "tavily_api_key" {
  type      = string
  sensitive = true
  ephemeral = true
}

variable "aviationstack_api_key" {
  type      = string
  sensitive = true
  ephemeral = true
}

variable "openweather_api_key" {
  type      = string
  sensitive = true
  ephemeral = true
}

variable "api_keys_version" {
  type        = number
  description = "Bump to push new API key values (write-only arguments are sent only when this changes)."
  default     = 1
}

# ---- the LLM gateway (gateway.tf) ----
variable "gateway_image_tag" {
  type        = string
  description = "Tag of the gateway image in ECR (immutable, like image_tag)."
  default     = "v1"
}

variable "gateway_keys_version" {
  type        = number
  description = "Bump to rotate every gateway key at once. Set it in gateway.auto.tfvars, never as -var, then follow RUNBOOK.md (rotating the keys)."
  default     = 1
}

variable "worker_budget_usd" {
  type        = number
  description = "The worker's gateway budget, USD per day (LiteLLM turns tokens into cost)."
  default     = 5
}

variable "worker_tpm" {
  type    = number
  default = 200000
}

variable "worker_rpm" {
  type    = number
  default = 60
}

variable "evals_budget_usd" {
  type        = number
  description = "The eval job's gateway budget, USD per day."
  default     = 3
}

variable "evals_tpm" {
  type    = number
  default = 100000
}

variable "evals_rpm" {
  type    = number
  default = 30
}
