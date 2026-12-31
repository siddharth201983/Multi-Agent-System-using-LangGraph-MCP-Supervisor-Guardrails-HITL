# AWS WAF for a CloudFront distribution, shared by both plans: managed rules
# plus a rate limit per IP (denial of wallet at the edge).
#
# CloudFront-scoped web ACLs must be created in us-east-1. The caller passes a
# us-east-1 provider: providers = { aws = aws.us_east_1 }.

variable "name" {
  type = string
}

variable "rate_limit_per_5min" {
  type    = number
  default = 300
}

resource "aws_wafv2_web_acl" "edge" {
  name  = var.name
  scope = "CLOUDFRONT"

  default_action {
    allow {}
  }

  # Denial of wallet at the edge: one IP can't flood the API.
  rule {
    name     = "rate-limit-per-ip"
    priority = 0
    action {
      block {}
    }
    statement {
      rate_based_statement {
        limit              = var.rate_limit_per_5min
        aggregate_key_type = "IP"
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "rate-limit-per-ip"
      sampled_requests_enabled   = true
    }
  }

  rule {
    name     = "aws-common"
    priority = 1
    override_action {
      none {}
    }
    statement {
      managed_rule_group_statement {
        vendor_name = "AWS"
        name        = "AWSManagedRulesCommonRuleSet"
        # Travel requests can be longer than this rule's 8 KB body limit;
        # the API enforces its own 64 KB cap.
        rule_action_override {
          name = "SizeRestrictions_BODY"
          action_to_use {
            count {}
          }
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "aws-common"
      sampled_requests_enabled   = true
    }
  }

  rule {
    name     = "aws-known-bad-inputs"
    priority = 2
    override_action {
      none {}
    }
    statement {
      managed_rule_group_statement {
        vendor_name = "AWS"
        name        = "AWSManagedRulesKnownBadInputsRuleSet"
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "aws-known-bad-inputs"
      sampled_requests_enabled   = true
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = var.name
    sampled_requests_enabled   = true
  }
}

output "arn" {
  value = aws_wafv2_web_acl.edge.arn
}
