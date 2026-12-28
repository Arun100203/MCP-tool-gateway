# prod environment. Backend settings come from backend.hcl (see backend.hcl.example):
#   terraform init -backend-config=backend.hcl
terraform {
  required_version = ">= 1.10"
  backend "s3" {}
  required_providers {
    aws    = { source = "hashicorp/aws", version = ">= 6.0, < 7.0" }
    random = { source = "hashicorp/random", version = ">= 3.6" }
  }
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "image_tag" {
  type        = string
  description = "Image tag pushed to the bootstrap ECR repository (CI passes the git SHA)."
}

variable "alert_emails" {
  type    = list(string)
  default = []
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "mcp-gateway", Environment = "prod", ManagedBy = "terraform" }
  }
}

data "aws_ecr_repository" "app" {
  name = "mcp-gateway"
}

module "gateway" {
  source    = "../../modules/gateway"
  name      = "mcp-gateway-prod"
  env       = "prod"
  region    = var.region
  image_uri = "${data.aws_ecr_repository.app.repository_url}:${var.image_tag}"

  # Budgets are account-wide: one environment owns the $5 budget.
  create_budget = false
  budget_usd    = 5
  alert_emails  = var.alert_emails

  api_throttle_rate      = 50
  point_in_time_recovery = true
  deletion_protection    = true
  force_destroy_bucket   = false
}

output "mcp_url" {
  value = module.gateway.mcp_url
}

output "connect_url" {
  value = module.gateway.connect_url
}

output "user_pool_id" {
  value = module.gateway.user_pool_id
}

output "claude_login_command" {
  value = module.gateway.claude_login_command
}

output "health_url" {
  value = module.gateway.health_url
}

output "savings_url" {
  value = module.gateway.savings_url
}

output "sync_function_name" {
  value = module.gateway.sync_function_name
}

output "cli_env" {
  value = module.gateway.cli_env
}
