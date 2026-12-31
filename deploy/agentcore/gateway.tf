# AgentCore Gateway: one MCP endpoint for all three tools, plus AgentCore
# Identity holding the API keys. The agent signs its MCP requests with its IAM
# role (authorizer AWS_IAM); the gateway adds each API key on the way out, so
# no key ever enters the agent's container.
#
# Tool names seen by the agent are "<target>___<tool>" (tripmate/tools.py,
# GATEWAY_TOOLS), so the target names below are part of the contract.

resource "aws_bedrockagentcore_api_key_credential_provider" "tavily" {
  name               = "${local.name}-tavily"
  api_key_wo         = var.tavily_api_key # write-only: never in plan or state
  api_key_wo_version = var.api_keys_version
}

resource "aws_bedrockagentcore_api_key_credential_provider" "aviationstack" {
  name               = "${local.name}-aviationstack"
  api_key_wo         = var.aviationstack_api_key
  api_key_wo_version = var.api_keys_version
}

resource "aws_bedrockagentcore_api_key_credential_provider" "openweather" {
  name               = "${local.name}-openweather"
  api_key_wo         = var.openweather_api_key
  api_key_wo_version = var.api_keys_version
}

resource "aws_bedrockagentcore_gateway" "tools" {
  name            = "${local.name}-tools"
  description     = "TripMate tools: Tavily (remote MCP), AviationStack and OpenWeatherMap (OpenAPI)"
  role_arn        = aws_iam_role.gateway.arn
  authorizer_type = "AWS_IAM" # callers sign with SigV4; the runtime role has InvokeGateway
  protocol_type   = "MCP"
}

# Tavily already runs an MCP server: the gateway proxies to it.
resource "aws_bedrockagentcore_gateway_target" "tavily" {
  name               = "tavily"
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id
  description        = "Tavily web search (remote MCP server)"

  credential_provider_configuration {
    api_key {
      provider_arn              = aws_bedrockagentcore_api_key_credential_provider.tavily.credential_provider_arn
      credential_location       = "HEADER"
      credential_parameter_name = "Authorization"
      credential_prefix         = "Bearer"
    }
  }

  target_configuration {
    mcp {
      mcp_server {
        endpoint = "https://mcp.tavily.com/mcp/"
      }
    }
  }

  # The gateway lists the server's tools when the target is created, using
  # the key: its role must already be allowed to read it.
  depends_on = [aws_iam_role_policy.gateway]
}

# AviationStack and OpenWeatherMap are plain REST APIs: an OpenAPI document
# turns each operation into an MCP tool. Their keys go in the query string,
# which is how those APIs expect them.
resource "aws_bedrockagentcore_gateway_target" "aviationstack" {
  name               = "aviationstack"
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id
  description        = "AviationStack airports and airlines (OpenAPI)"

  credential_provider_configuration {
    api_key {
      provider_arn              = aws_bedrockagentcore_api_key_credential_provider.aviationstack.credential_provider_arn
      credential_location       = "QUERY_PARAMETER"
      credential_parameter_name = "access_key"
    }
  }

  target_configuration {
    mcp {
      open_api_schema {
        inline_payload {
          payload = file("${path.module}/openapi/aviationstack.json")
        }
      }
    }
  }

  depends_on = [aws_iam_role_policy.gateway]
}

resource "aws_bedrockagentcore_gateway_target" "openweather" {
  name               = "openweather"
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id
  description        = "OpenWeatherMap current weather and forecast (OpenAPI)"

  credential_provider_configuration {
    api_key {
      provider_arn              = aws_bedrockagentcore_api_key_credential_provider.openweather.credential_provider_arn
      credential_location       = "QUERY_PARAMETER"
      credential_parameter_name = "appid"
    }
  }

  target_configuration {
    mcp {
      open_api_schema {
        inline_payload {
          payload = file("${path.module}/openapi/openweather.json")
        }
      }
    }
  }

  depends_on = [aws_iam_role_policy.gateway]
}
