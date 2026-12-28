terraform {
  required_version = ">= 1.10"
  required_providers {
    aws    = { source = "hashicorp/aws", version = ">= 6.0, < 7.0" }
    random = { source = "hashicorp/random", version = ">= 3.6" }
  }
}

output "mcp_url" {
  description = "MCP endpoint for agents (Streamable HTTP)."
  value       = "${aws_apigatewayv2_api.http.api_endpoint}/mcp"
}

output "health_url" {
  value = "${aws_apigatewayv2_api.http.api_endpoint}/health"
}

output "savings_url" {
  value = "${aws_apigatewayv2_api.http.api_endpoint}/v1/savings"
}

output "table_name" {
  value = aws_dynamodb_table.main.name
}

output "bucket" {
  value = aws_s3_bucket.main.bucket
}

output "jobs_queue_url" {
  value = aws_sqs_queue.jobs.url
}

output "events_topic_arn" {
  value = aws_sns_topic.events.arn
}

output "alerts_topic_arn" {
  value = aws_sns_topic.alerts.arn
}

output "sync_function_name" {
  value = aws_lambda_function.fn["sync"].function_name
}

output "connect_url" {
  description = "Where people connect their own accounts"
  value       = "${aws_apigatewayv2_api.http.api_endpoint}/connect"
}

output "user_pool_id" {
  value = aws_cognito_user_pool.main.id
}

output "claude_login_command" {
  description = "Each person runs this once, then signs in with /mcp"
  value       = "claude mcp add --transport http --client-id ${aws_cognito_user_pool_client.login["mcp"].id} --callback-port ${var.login_callback_port} mcp-gateway ${aws_apigatewayv2_api.http.api_endpoint}/mcp"
}

output "ssm_prefix" {
  value = local.ssm_prefix
}

output "cli_env" {
  description = "Export these to run mcp-gateway CLI commands (keys, tools approve, savings) against this environment."
  value = {
    MGW_BACKEND            = "aws"
    MGW_ENV                = var.env
    MGW_TABLE_NAME         = aws_dynamodb_table.main.name
    MGW_BUCKET             = aws_s3_bucket.main.bucket
    MGW_SSM_PREFIX         = local.ssm_prefix
    MGW_API_KEY_PEPPER_REF = "ssm:${aws_ssm_parameter.pepper.name}"
    MGW_CONFIG_PATH        = "config/gateway.aws.yaml"
    MGW_USER_TOKEN_KEY_REF = "ssm:${aws_ssm_parameter.user_token_key.name}"
    MGW_EMBEDDER           = var.embedder # must match the live index, or `sync` would replace it with another model's
    AWS_REGION             = var.region
  }
}
