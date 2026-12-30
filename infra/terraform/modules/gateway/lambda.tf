# Six functions from one image; each gets its own least-privilege role.

locals {
  env = merge({
    MGW_ENV                   = var.env
    MGW_BACKEND               = "aws"
    MGW_LOG_LEVEL             = "INFO"
    MGW_TABLE_NAME            = aws_dynamodb_table.main.name
    MGW_BUCKET                = aws_s3_bucket.main.bucket
    MGW_JOB_QUEUE_URL         = aws_sqs_queue.jobs.url
    MGW_EVENTS_TOPIC_ARN      = aws_sns_topic.events.arn
    MGW_ECS_CLUSTER           = var.enable_fargate ? aws_ecs_cluster.jobs.name : ""
    MGW_ECS_TASK_DEFINITION   = var.enable_fargate ? "${var.name}-job" : "" # family: always the latest revision
    MGW_ECS_SUBNETS           = join(",", data.aws_subnets.default.ids)
    MGW_ECS_SECURITY_GROUPS   = aws_security_group.job.id
    MGW_SSM_PREFIX            = local.ssm_prefix
    MGW_API_KEY_PEPPER_REF    = "ssm:${aws_ssm_parameter.pepper.name}"
    MGW_USER_TOKEN_KEY_REF    = "ssm:${aws_ssm_parameter.user_token_key.name}"
    MGW_PUBLIC_URL            = aws_apigatewayv2_api.http.api_endpoint
    MGW_AUTH_MODE             = "both" # gateway keys and Cognito logins
    MGW_JWT_ISSUER            = "https://${aws_cognito_user_pool.main.endpoint}"
    MGW_JWT_AUDIENCE          = join(",", [for c in aws_cognito_user_pool_client.login : c.id])
    MGW_LOGIN_URL             = "https://${aws_cognito_user_pool_domain.main.domain}.auth.${data.aws_region.current.region}.amazoncognito.com"
    MGW_LOGIN_WEB_CLIENT_ID   = aws_cognito_user_pool_client.login["web"].id
    MGW_EMBEDDER              = var.embedder
    MGW_EMF_ENABLED           = "true"
    MGW_RESULT_RETENTION_DAYS = tostring(var.result_retention_days)
    MGW_AWS_READ_ROLE_ARN     = aws_iam_role.aws_read.arn
    MGW_LAMBDA_JOB_MAX_S      = tostring(min(600, var.worker_timeout_s - 60))
  }, var.extra_env)

  functions = {
    api = {
      handler = "mcp_gateway.entrypoints.aws.http_handler"
      memory  = var.api_memory_mb
      timeout = 29 # API Gateway HTTP API maximum is 30 s
      env     = { MGW_TRUST_APIGW_AUTHORIZER = "true" }
      perms   = ["ddb", "s3_rw", "sqs_send", "sns", "ssm", "bedrock", "ecs", "aws_read"]
    }
    authorizer = {
      handler = "mcp_gateway.entrypoints.aws.authorizer_handler"
      memory  = 512 # Lambda CPU scales with memory; 256 MB was too slow for a cold start
      timeout = 10
      env     = {}
      perms   = ["ddb_read_keys", "ssm_pepper"]
    }
    worker = {
      handler = "mcp_gateway.entrypoints.aws.worker_handler"
      memory  = 1024
      timeout = var.worker_timeout_s
      env     = {}
      perms   = ["ddb", "s3_rw", "sns", "ssm", "bedrock", "ecs", "sqs_consume", "aws_read"]
    }
    notifier = {
      handler = "mcp_gateway.entrypoints.aws.notifier_handler"
      memory  = 256
      timeout = 30
      env     = {}
      perms   = ["s3_read", "ssm_webhook", "notifier_dlq"]
    }
    sweeper = {
      handler = "mcp_gateway.entrypoints.aws.sweeper_handler"
      memory  = 256
      timeout = 120
      env     = {}
      perms   = ["ddb", "sns", "ssm", "ecs"]
    }
    sync = {
      handler = "mcp_gateway.entrypoints.aws.sync_handler"
      memory  = 1024
      timeout = 300
      env     = {}
      perms   = ["ddb", "s3_rw", "ssm", "bedrock", "aws_read"]
    }
  }
}

resource "aws_cloudwatch_log_group" "fn" {
  for_each          = local.functions
  name              = "/aws/lambda/${var.name}-${each.key}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "fn" {
  for_each      = local.functions
  function_name = "${var.name}-${each.key}"
  role          = aws_iam_role.fn[each.key].arn
  package_type  = "Image"
  image_uri     = var.image_uri
  architectures = ["arm64"]
  memory_size   = each.value.memory
  timeout       = each.value.timeout

  reserved_concurrent_executions = each.key == "api" ? var.api_reserved_concurrency : -1

  image_config {
    command = [each.value.handler]
  }
  environment {
    variables = merge(local.env, each.value.env)
  }
  depends_on = [aws_cloudwatch_log_group.fn, aws_iam_role_policy.fn]
}
