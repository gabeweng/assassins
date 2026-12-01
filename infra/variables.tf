variable "name" {
  description = "Prefix for every resource (the class account is shared)."
  type        = string
  default     = "assassins"
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "aws_profile" {
  type    = string
  default = "cis1912"
}

variable "image_tag" {
  description = "Image tag for the task definitions Terraform itself registers (first apply only). Deploys register their own revisions pinned to the git SHA."
  type        = string
  default     = "latest"
}

variable "alarm_topic_arn" {
  description = "Existing SNS topic for alarm notifications. Empty = alarms visible in console only."
  type        = string
  default     = ""
}

variable "alert_email" {
  description = "Email for the budget alert (only used when enable_budget = true)."
  type        = string
  default     = ""
}

variable "enable_budget" {
  description = "Create an AWS Budgets alarm. Off by default: the class account denies budgets:* to students."
  type        = bool
  default     = false
}

variable "monthly_budget_usd" {
  type    = number
  default = 60
}

variable "github_repo" {
  description = "owner/repo allowed to deploy via GitHub OIDC. Empty = no CI deploy role."
  type        = string
  default     = ""
}

variable "github_oidc_provider_arn" {
  description = "Existing GitHub OIDC provider ARN (it is one per account; students can't create it)."
  type        = string
  default     = ""
}
