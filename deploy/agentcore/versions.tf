terraform {
  # 1.11+ for write-only arguments (api_key_wo): the API keys are sent to AWS
  # but never written to the plan or the state file.
  required_version = ">= 1.11"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.7"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.7"
    }
  }

  # Local state on purpose: a short-lived test stack, created and destroyed
  # from one laptop. A shared stack would use an S3 backend with locking.
}

# AWS WAF for CloudFront must live in us-east-1, whatever var.region is.
provider "aws" {
  alias  = "us_east_1"
  region = "us-east-1"

  default_tags {
    tags = {
      Project   = "tripmate"
      Plan      = "B-agentcore"
      ManagedBy = "terraform"
    }
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "tripmate"
      Plan      = "B-agentcore"
      ManagedBy = "terraform"
    }
  }
}
