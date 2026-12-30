# The role behind the "aws" MCP server: engineers can look at this account's resources, never change them.
# IAM enforces that, whatever a script asks for.

data "aws_iam_policy_document" "aws_read_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = [for f in ["api", "worker", "sync"] : aws_iam_role.fn[f].arn]
    }
  }
}

resource "aws_iam_role" "aws_read" {
  name                 = "${var.name}-aws-read"
  assume_role_policy   = data.aws_iam_policy_document.aws_read_trust.json
  max_session_duration = 3600
}

# Lists and describes resources. Unlike ReadOnlyAccess it does not read S3 objects, table rows or log lines.
resource "aws_iam_role_policy_attachment" "aws_read" {
  role       = aws_iam_role.aws_read.name
  policy_arn = "arn:aws:iam::aws:policy/job-function/ViewOnlyAccess"
}

data "aws_iam_policy_document" "aws_read_extra" {
  statement {
    sid       = "Alarms" # missing from ViewOnlyAccess
    actions   = ["cloudwatch:DescribeAlarms", "cloudwatch:DescribeAlarmHistory"]
    resources = ["*"]
  }
  statement {
    sid    = "NoStoredData"
    effect = "Deny"
    actions = [
      "s3:GetObject*", "dynamodb:GetItem", "dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:Scan",
      "dynamodb:PartiQLSelect", "secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue",
      "ssm:GetParameter*", "kms:Decrypt", "sqs:ReceiveMessage", "sts:AssumeRole",
    ]
    resources = ["*"]
  }
  # These are allowed by ViewOnlyAccess but can return start-up scripts, which often contain passwords.
  statement {
    sid    = "NoStartupScripts"
    effect = "Deny"
    actions = [
      "ec2:DescribeInstanceAttribute", "ec2:DescribeLaunchTemplateVersions", "ec2:DescribeSpotInstanceRequests",
      "ec2:DescribeSpotFleetRequests", "autoscaling:DescribeLaunchConfigurations",
    ]
    resources = ["*"]
  }
  statement {
    sid       = "NoApiKeyValues"
    effect    = "Deny"
    actions   = ["apigateway:GET"]
    resources = ["arn:aws:apigateway:*::/apikeys*", "arn:aws:apigateway:*::/usageplans/*/keys*"]
  }
}

resource "aws_iam_role_policy" "aws_read_extra" {
  name   = "limits"
  role   = aws_iam_role.aws_read.id
  policy = data.aws_iam_policy_document.aws_read_extra.json
}
