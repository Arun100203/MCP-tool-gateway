# Least privilege: each function's role gets only the statement groups listed in local.functions[*].perms.

locals {
  task_def_arn_pattern = "arn:aws:ecs:${var.region}:${local.account_id}:task-definition/${var.name}-job:*"

  statements = {
    ddb = [{
      sid = "DynamoTable"
      actions = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
      "dynamodb:Query", "dynamodb:BatchGetItem", "dynamodb:BatchWriteItem", "dynamodb:ConditionCheckItem"]
      resources  = [aws_dynamodb_table.main.arn]
      conditions = []
    }]
    # The authorizer runs before anyone is identified, so it can only look keys up and read the one secret it needs.
    ddb_read_keys = [{
      sid        = "ReadKeys", actions = ["dynamodb:GetItem"], resources = [aws_dynamodb_table.main.arn],
      conditions = [{ test = "ForAllValues:StringLike", variable = "dynamodb:LeadingKeys", values = ["KEY#*"] }]
    }]
    ssm_pepper = [
      { sid = "Pepper", actions = ["ssm:GetParameter"], resources = [aws_ssm_parameter.pepper.arn], conditions = [] },
      { sid = "DecryptPepper", actions = ["kms:Decrypt"], resources = ["*"],
      conditions = [{ test = "StringEquals", variable = "kms:ViaService", values = ["ssm.${var.region}.amazonaws.com"] }] },
    ]
    ssm_webhook = [
      { sid       = "WebhookSecrets", actions = ["ssm:GetParameter"],
        resources = ["arn:aws:ssm:${var.region}:${local.account_id}:parameter${local.ssm_prefix}/webhook-secrets/*", aws_ssm_parameter.pepper.arn],
      conditions = [] },
      { sid = "DecryptWebhook", actions = ["kms:Decrypt"], resources = ["*"],
      conditions = [{ test = "StringEquals", variable = "kms:ViaService", values = ["ssm.${var.region}.amazonaws.com"] }] },
    ]
    s3_rw = [
      { sid = "BucketObjects", actions = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      resources = ["${aws_s3_bucket.main.arn}/*"], conditions = [] },
      { sid = "BucketList", actions = ["s3:ListBucket"], resources = [aws_s3_bucket.main.arn], conditions = [] },
    ]
    s3_read = [
      { sid = "BucketRead", actions = ["s3:GetObject"], resources = ["${aws_s3_bucket.main.arn}/results/*"],
      conditions = [] },
    ]
    sqs_send = [{ sid = "JobQueueSend", actions = ["sqs:SendMessage"], resources = [aws_sqs_queue.jobs.arn],
    conditions = [] }]
    sqs_consume = [{
      sid       = "JobQueueConsume"
      actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes", "sqs:ChangeMessageVisibility"]
      resources = [aws_sqs_queue.jobs.arn]
    conditions = [] }]
    notifier_dlq = [{ sid = "WebhookDlq", actions = ["sqs:SendMessage"], resources = [aws_sqs_queue.notifier_dlq.arn],
    conditions = [] }]
    sns = [{ sid = "JobEvents", actions = ["sns:Publish"], resources = [aws_sns_topic.events.arn], conditions = [] }]
    ssm = [
      { sid       = "Parameters", actions = ["ssm:GetParameter", "ssm:GetParameters"],
        resources = ["arn:aws:ssm:${var.region}:${local.account_id}:parameter${local.ssm_prefix}/*"],
      conditions = [] },
      { sid = "DecryptSecureString", actions = ["kms:Decrypt"], resources = ["*"],
      conditions = [{ test = "StringEquals", variable = "kms:ViaService", values = ["ssm.${var.region}.amazonaws.com"] }] },
    ]
    bedrock = [{
      sid        = "TitanEmbeddings"
      actions    = ["bedrock:InvokeModel"]
      resources  = ["arn:aws:bedrock:${var.region}::foundation-model/amazon.titan-embed-text-v2:0"]
      conditions = []
    }]
    aws_read = [{ sid = "BecomeReadOnly", actions = ["sts:AssumeRole"], resources = [aws_iam_role.aws_read.arn],
    conditions = [] }]
    ecs = [
      { sid = "RunJobTask", actions = ["ecs:RunTask"], resources = [local.task_def_arn_pattern], conditions = [] },
      # RunTask with tags (mgw:job_id) also needs TagResource, allowed only as part of RunTask.
      { sid = "TagJobTasksOnLaunch", actions = ["ecs:TagResource"], resources = ["*"],
      conditions = [{ test = "StringEquals", variable = "ecs:CreateAction", values = ["RunTask"] }] },
      { sid = "ManageJobTasks", actions = ["ecs:StopTask", "ecs:DescribeTasks"], resources = ["*"],
      conditions = [{ test = "ArnEquals", variable = "ecs:cluster", values = [aws_ecs_cluster.jobs.arn] }] },
      { sid       = "PassJobRoles", actions = ["iam:PassRole"],
        resources = [aws_iam_role.ecs_execution.arn, aws_iam_role.job_task.arn],
      conditions = [{ test = "StringEquals", variable = "iam:PassedToService", values = ["ecs-tasks.amazonaws.com"] }] },
    ]
  }

  job_task_perms = ["ddb", "s3_rw", "sns", "ssm", "bedrock"]
}

data "aws_iam_policy_document" "lambda_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "fn" {
  for_each           = local.functions
  name               = "${var.name}-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.lambda_trust.json
}

resource "aws_iam_role_policy_attachment" "fn_logs" {
  for_each   = local.functions
  role       = aws_iam_role.fn[each.key].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "fn" {
  for_each = local.functions
  dynamic "statement" {
    for_each = flatten([for p in each.value.perms : local.statements[p]])
    content {
      sid       = statement.value.sid
      actions   = statement.value.actions
      resources = statement.value.resources
      dynamic "condition" {
        for_each = statement.value.conditions
        content {
          test     = condition.value.test
          variable = condition.value.variable
          values   = condition.value.values
        }
      }
    }
  }
}

resource "aws_iam_role_policy" "fn" {
  for_each = local.functions
  name     = "app"
  role     = aws_iam_role.fn[each.key].id
  policy   = data.aws_iam_policy_document.fn[each.key].json
}

# ------------------------------------------------------------------------------------------- ECS roles

data "aws_iam_policy_document" "ecs_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ecs_execution" {
  name               = "${var.name}-ecs-exec"
  assume_role_policy = data.aws_iam_policy_document.ecs_trust.json
}

resource "aws_iam_role_policy_attachment" "ecs_execution" {
  role       = aws_iam_role.ecs_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role" "job_task" {
  name               = "${var.name}-job-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_trust.json
}

data "aws_iam_policy_document" "job_task" {
  dynamic "statement" {
    for_each = flatten([for p in local.job_task_perms : local.statements[p]])
    content {
      sid       = statement.value.sid
      actions   = statement.value.actions
      resources = statement.value.resources
      dynamic "condition" {
        for_each = statement.value.conditions
        content {
          test     = condition.value.test
          variable = condition.value.variable
          values   = condition.value.values
        }
      }
    }
  }
}

resource "aws_iam_role_policy" "job_task" {
  name   = "app"
  role   = aws_iam_role.job_task.id
  policy = data.aws_iam_policy_document.job_task.json
}
