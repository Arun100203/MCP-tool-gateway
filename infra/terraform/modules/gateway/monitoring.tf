# Cost and health guards: $5 monthly budget, alarms on errors, dead letters and runaway traffic.

resource "aws_sns_topic" "alerts" {
  name = "${var.name}-alerts"
}

data "aws_iam_policy_document" "alerts" {
  statement {
    sid       = "BudgetsAndAlarms"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
    principals {
      type        = "Service"
      identifiers = ["budgets.amazonaws.com", "cloudwatch.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_sns_topic_policy" "alerts" {
  arn    = aws_sns_topic.alerts.arn
  policy = data.aws_iam_policy_document.alerts.json
}

resource "aws_sns_topic_subscription" "alert_email" {
  for_each  = toset(var.alert_emails)
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = each.key
}

resource "aws_budgets_budget" "monthly" {
  count        = var.create_budget ? 1 : 0
  name         = "${var.name}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  dynamic "notification" {
    for_each = [
      { type = "ACTUAL", pct = 50 },     # $2.50 with the default budget
      { type = "ACTUAL", pct = 80 },     # $4.00
      { type = "FORECASTED", pct = 100 } # projected to pass $5 this month
    ]
    content {
      comparison_operator        = "GREATER_THAN"
      notification_type          = notification.value.type
      threshold                  = notification.value.pct
      threshold_type             = "PERCENTAGE"
      subscriber_email_addresses = var.alert_emails
      subscriber_sns_topic_arns  = [aws_sns_topic.alerts.arn]
    }
  }
}

locals {
  alarms = {
    api-errors = {
      namespace   = "AWS/Lambda", metric = "Errors", stat = "Sum", period = 300, threshold = 5
      dimensions  = { FunctionName = aws_lambda_function.fn["api"].function_name }
      description = "Gateway Lambda errors (unhandled exceptions or timeouts)"
    }
    api-invocations-daily = {
      namespace   = "AWS/Lambda", metric = "Invocations", stat = "Sum", period = 86400,
      threshold   = var.daily_invocation_alarm
      dimensions  = { FunctionName = aws_lambda_function.fn["api"].function_name }
      description = "Unusual traffic: possible runaway agent. Set api_reserved_concurrency = 0 to stop it."
    }
    api-5xx = {
      namespace   = "AWS/ApiGateway", metric = "5xx", stat = "Sum", period = 300, threshold = 10
      dimensions  = { ApiId = aws_apigatewayv2_api.http.id, Stage = "$default" }
      description = "HTTP API 5xx responses"
    }
    jobs-dlq = {
      namespace   = "AWS/SQS", metric = "ApproximateNumberOfMessagesVisible", stat = "Maximum", period = 300,
      threshold   = 0
      dimensions  = { QueueName = aws_sqs_queue.jobs_dlq.name }
      description = "Job messages that failed dispatch 3 times"
    }
    webhook-dlq = {
      namespace   = "AWS/SQS", metric = "ApproximateNumberOfMessagesVisible", stat = "Maximum", period = 300,
      threshold   = 0
      dimensions  = { QueueName = aws_sqs_queue.notifier_dlq.name }
      description = "Webhooks that could not be delivered after retries"
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "this" {
  for_each            = local.alarms
  alarm_name          = "${var.name}-${each.key}"
  alarm_description   = each.value.description
  namespace           = each.value.namespace
  metric_name         = each.value.metric
  statistic           = each.value.stat
  period              = each.value.period
  evaluation_periods  = 1
  threshold           = each.value.threshold
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  dimensions          = each.value.dimensions
  alarm_actions       = [aws_sns_topic.alerts.arn]
}
