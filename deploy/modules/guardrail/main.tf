# Amazon Bedrock Guardrail for TripMate: layer 2 of the input check and the
# output check. A numbered version is published and pinned: DRAFT changes
# whenever someone edits the guardrail in the console, so production never
# points at it (tripmate/settings.py refuses DRAFT when APP_ENV=prod).

variable "name" {
  type = string
}

resource "aws_bedrock_guardrail" "this" {
  name                      = var.name
  description               = "TripMate input and output checks"
  blocked_input_messaging   = "TripMate can't help with that request. It's happy to help plan a safe, legal trip instead."
  blocked_outputs_messaging = "The generated plan was withheld by TripMate's output safety check."

  content_policy_config {
    # HIGH blocks the most. Violence and misconduct are MEDIUM on input so
    # travel-safety questions ("is this area safe at night?") still pass.
    # Re-run the guardrail eval with this guardrail on to measure false blocks.
    filters_config {
      type            = "HATE"
      input_strength  = "HIGH"
      output_strength = "HIGH"
    }
    filters_config {
      type            = "INSULTS"
      input_strength  = "HIGH"
      output_strength = "HIGH"
    }
    filters_config {
      type            = "SEXUAL"
      input_strength  = "HIGH"
      output_strength = "HIGH"
    }
    filters_config {
      type            = "VIOLENCE"
      input_strength  = "MEDIUM"
      output_strength = "MEDIUM"
    }
    filters_config {
      type            = "MISCONDUCT"
      input_strength  = "MEDIUM"
      output_strength = "HIGH"
    }
    filters_config {
      type            = "PROMPT_ATTACK"
      input_strength  = "HIGH"
      output_strength = "NONE" # prompt attacks are an input-only filter
    }
  }

  sensitive_information_policy_config {
    pii_entities_config {
      type   = "AWS_ACCESS_KEY"
      action = "BLOCK"
    }
    pii_entities_config {
      type   = "AWS_SECRET_KEY"
      action = "BLOCK"
    }
    pii_entities_config {
      type   = "CREDIT_DEBIT_CARD_NUMBER"
      action = "ANONYMIZE"
    }
  }

  word_policy_config {
    managed_word_lists_config {
      type = "PROFANITY"
    }
  }
}

resource "aws_bedrock_guardrail_version" "this" {
  guardrail_arn = aws_bedrock_guardrail.this.guardrail_arn
  description   = "Pinned for TripMate"
}

output "id" {
  value = aws_bedrock_guardrail.this.guardrail_id
}

output "arn" {
  value = aws_bedrock_guardrail.this.guardrail_arn
}

output "version" {
  value = aws_bedrock_guardrail_version.this.version
}
