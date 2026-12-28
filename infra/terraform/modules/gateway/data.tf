data "aws_region" "current" {}

# State: DynamoDB (registry, jobs, keys, usage, cache), S3 (search index, job results), SSM (secrets).

data "aws_caller_identity" "me" {}

locals {
  account_id = data.aws_caller_identity.me.account_id
  ssm_prefix = "/mcp-gateway/${var.env}"
}

resource "aws_dynamodb_table" "main" {
  name                        = var.name
  billing_mode                = "PAY_PER_REQUEST" # no idle cost
  hash_key                    = "pk"
  range_key                   = "sk"
  deletion_protection_enabled = var.deletion_protection

  attribute {
    name = "pk"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "S"
  }
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
  point_in_time_recovery {
    enabled = var.point_in_time_recovery
  }
}

resource "aws_s3_bucket" "main" {
  bucket        = "${var.name}-${local.account_id}"
  force_destroy = var.force_destroy_bucket
}

resource "aws_s3_bucket_ownership_controls" "main" {
  bucket = aws_s3_bucket.main.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_public_access_block" "main" {
  bucket                  = aws_s3_bucket.main.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "main" {
  bucket = aws_s3_bucket.main.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "main" {
  bucket = aws_s3_bucket.main.id
  rule {
    id     = "expire-job-results"
    status = "Enabled"
    filter { prefix = "results/" }
    expiration { days = var.result_retention_days }
  }
  rule {
    id     = "abort-multipart"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload { days_after_initiation = 1 }
  }
}

data "aws_iam_policy_document" "bucket" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.main.arn, "${aws_s3_bucket.main.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "main" {
  bucket     = aws_s3_bucket.main.id
  policy     = data.aws_iam_policy_document.bucket.json
  depends_on = [aws_s3_bucket_public_access_block.main]
}

# Secrets are generated here and stored as SecureString (free standard tier). They also live in Terraform
# state, which is why the state bucket is private and encrypted. Rotate by editing the parameter; Terraform
# ignores later value changes.
resource "random_password" "pepper" {
  length  = 48
  special = false
}

resource "aws_ssm_parameter" "pepper" {
  name  = "${local.ssm_prefix}/api-key-pepper"
  type  = "SecureString"
  value = random_password.pepper.result
  lifecycle { ignore_changes = [value] }
}

# Encrypts people's own upstream tokens in DynamoDB. Changing it makes everyone connect their accounts again.
resource "random_password" "user_token_key" {
  length  = 48
  special = false
}

resource "aws_ssm_parameter" "user_token_key" {
  name  = "${local.ssm_prefix}/user-token-key"
  type  = "SecureString"
  value = random_password.user_token_key.result
  lifecycle { ignore_changes = [value] }
}

resource "random_password" "webhook" {
  for_each = toset(var.webhook_tenants)
  length   = 48
  special  = false
}

resource "aws_ssm_parameter" "webhook" {
  for_each = toset(var.webhook_tenants)
  name     = "${local.ssm_prefix}/webhook-secrets/${each.key}"
  type     = "SecureString"
  value    = random_password.webhook[each.key].result
  lifecycle { ignore_changes = [value] }
}
