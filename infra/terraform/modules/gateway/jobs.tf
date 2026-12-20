# Long-running jobs: SQS queue -> worker Lambda (<= 10 min) or one-off Fargate task (no time limit).
# Job events: SNS topic -> notifier Lambda -> signed webhook. Sweeper and registry sync run on schedules.

resource "aws_sqs_queue" "jobs_dlq" {
  name                      = "${var.name}-jobs-dlq"
  message_retention_seconds = 1209600 # 14 days
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "jobs" {
  name                       = "${var.name}-jobs"
  visibility_timeout_seconds = var.worker_timeout_s + 30 # must exceed the worker timeout
  message_retention_seconds  = 345600
  receive_wait_time_seconds  = 20
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.jobs_dlq.arn
    maxReceiveCount     = 3
  })
}

resource "aws_lambda_event_source_mapping" "worker" {
  event_source_arn        = aws_sqs_queue.jobs.arn
  function_name           = aws_lambda_function.fn["worker"].arn
  batch_size              = 1
  function_response_types = ["ReportBatchItemFailures"]
  scaling_config {
    maximum_concurrency = max(2, var.worker_max_concurrency)
  }
}

resource "aws_sns_topic" "events" {
  name = "${var.name}-job-events"
}

resource "aws_sqs_queue" "notifier_dlq" {
  name                      = "${var.name}-webhook-dlq"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sns_topic_subscription" "notifier" {
  topic_arn = aws_sns_topic.events.arn
  protocol  = "lambda"
  endpoint  = aws_lambda_function.fn["notifier"].arn
  # Only events with a callback URL invoke the notifier (no cost for polled jobs).
  filter_policy = jsonencode({ has_callback = ["yes"] })
}

resource "aws_lambda_permission" "sns_notifier" {
  statement_id  = "AllowSNS"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.fn["notifier"].function_name
  principal     = "sns.amazonaws.com"
  source_arn    = aws_sns_topic.events.arn
}

# Webhook delivery retries: 2 Lambda async retries (about 1 and 3 minutes apart), then the DLQ for inspection.
resource "aws_lambda_function_event_invoke_config" "notifier" {
  function_name                = aws_lambda_function.fn["notifier"].function_name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 3600
  destination_config {
    on_failure { destination = aws_sqs_queue.notifier_dlq.arn }
  }
}

# ---------------------------------------------------------------------------------------------- schedules

resource "aws_cloudwatch_event_rule" "sweeper" {
  name                = "${var.name}-sweeper"
  schedule_expression = var.sweeper_schedule
}

resource "aws_cloudwatch_event_target" "sweeper" {
  rule = aws_cloudwatch_event_rule.sweeper.name
  arn  = aws_lambda_function.fn["sweeper"].arn
}

resource "aws_cloudwatch_event_rule" "sync" {
  name                = "${var.name}-sync"
  schedule_expression = var.sync_schedule
}

resource "aws_cloudwatch_event_target" "sync" {
  rule = aws_cloudwatch_event_rule.sync.name
  arn  = aws_lambda_function.fn["sync"].arn
}

resource "aws_lambda_permission" "events" {
  for_each = {
    sweeper = aws_cloudwatch_event_rule.sweeper.arn
    sync    = aws_cloudwatch_event_rule.sync.arn
  }
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.fn[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = each.value
}

# ------------------------------------------------------------------------------------- Fargate job runner

# Default VPC, public subnets with a public IP: no NAT gateway (~$32/month) needed. Nothing can connect in.
data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

resource "aws_security_group" "job" {
  name        = "${var.name}-job"
  description = "Fargate job runner: outbound only"
  vpc_id      = data.aws_vpc.default.id
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_ecs_cluster" "jobs" {
  name = "${var.name}-jobs"
  setting {
    name  = "containerInsights"
    value = "disabled" # paid feature
  }
}

resource "aws_cloudwatch_log_group" "job" {
  name              = "/ecs/${var.name}-job"
  retention_in_days = var.log_retention_days
}

resource "aws_ecs_task_definition" "job" {
  family                   = "${var.name}-job"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.fargate_cpu
  memory                   = var.fargate_memory
  execution_role_arn       = aws_iam_role.ecs_execution.arn
  task_role_arn            = aws_iam_role.job_task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }
  container_definitions = jsonencode([{
    name        = "job-runner"
    image       = var.image_uri
    essential   = true
    entryPoint  = ["python", "-m", "mcp_gateway.entrypoints.fargate_job"]
    command     = []
    stopTimeout = 30
    environment = [for k, v in local.env : { name = k, value = v }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.job.name
        "awslogs-region"        = var.region
        "awslogs-stream-prefix" = "job"
      }
    }
  }])
}
