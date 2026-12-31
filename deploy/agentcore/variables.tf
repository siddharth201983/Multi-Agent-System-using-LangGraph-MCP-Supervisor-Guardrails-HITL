variable "region" {
  type    = string
  default = "us-east-1"
}

variable "image_tag" {
  type        = string
  description = "Tag of the agent image in ECR. Tags are immutable: use a new one (v1, v2, ...) for every build."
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

variable "enable_waf" {
  type        = bool
  description = "AWS WAF on CloudFront (managed rules + a rate limit per IP). About USD 6/month, prorated."
  default     = true
}

variable "waf_rate_limit_per_5min" {
  type    = number
  default = 300
}

variable "log_retention_days" {
  type    = number
  default = 3
}

# ---- API keys for the tools ----
# Ephemeral + write-only: Terraform sends them to AgentCore Identity and keeps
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
