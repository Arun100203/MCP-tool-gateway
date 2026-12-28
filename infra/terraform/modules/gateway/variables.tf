variable "name" {
  type        = string
  description = "Resource name prefix, e.g. mcp-gateway-dev. Must start with the project name used in bootstrap (IAM scope)."
}

variable "env" {
  type = string
}

variable "region" {
  type = string
}

variable "image_uri" {
  type        = string
  description = "ECR image (repository:tag) used by every Lambda and the Fargate job runner."
}

# ------------------------------------------------------------------------------------------------ cost guards

variable "create_budget" {
  type        = bool
  default     = true
  description = "AWS Budgets are account-wide: create the budget from one environment only."
}

variable "budget_usd" {
  type    = number
  default = 5
}

variable "alert_emails" {
  type        = list(string)
  default     = []
  description = "Budget and alarm notifications. Each address must confirm the SNS subscription email."
}

variable "daily_invocation_alarm" {
  type        = number
  default     = 50000
  description = "Alarm when the API Lambda exceeds this many invocations in a day (runaway agent guard)."
}

variable "api_reserved_concurrency" {
  type        = number
  default     = -1
  description = "-1 = unreserved. Set 0 to switch the API off instantly (kill switch)."
}

variable "api_throttle_rate" {
  type    = number
  default = 20
}

variable "api_throttle_burst" {
  type    = number
  default = 40
}

variable "worker_max_concurrency" {
  type        = number
  default     = 5
  description = "Max concurrent job workers (SQS event source maximum_concurrency, minimum 2)."
}

# -------------------------------------------------------------------------------------------------- runtime

variable "api_memory_mb" {
  type    = number
  default = 1024
}

variable "worker_timeout_s" {
  type        = number
  default     = 900
  description = "Lambda job worker timeout. Jobs expected to take longer go to Fargate."
}

variable "log_retention_days" {
  type    = number
  default = 14
}

variable "embedder" {
  type    = string
  default = "bedrock"
}

variable "sync_schedule" {
  type    = string
  default = "rate(6 hours)"
}

variable "sweeper_schedule" {
  type    = string
  default = "rate(5 minutes)"
}

variable "enable_fargate" {
  type    = bool
  default = true
}

variable "fargate_cpu" {
  type    = number
  default = 512
}

variable "fargate_memory" {
  type    = number
  default = 1024
}

variable "result_retention_days" {
  type    = number
  default = 7
}

variable "webhook_tenants" {
  type        = list(string)
  default     = ["default"]
  description = "Tenants that get a generated webhook signing secret in SSM."
}

variable "point_in_time_recovery" {
  type    = bool
  default = false
}

variable "deletion_protection" {
  type    = bool
  default = false
}

variable "force_destroy_bucket" {
  type    = bool
  default = false
}

variable "extra_env" {
  type        = map(string)
  default     = {}
  description = "Additional MGW_* settings for every function and the job runner."
}

variable "login_mfa" {
  type        = string
  description = "Authenticator-app code at sign-in: OFF, OPTIONAL (each person chooses) or ON (required)."
  default     = "OPTIONAL"
}

variable "login_callback_port" {
  type        = number
  description = "Local port Claude Code listens on during sign-in."
  default     = 8765
}
