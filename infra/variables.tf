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

variable "chat_enabled" {
  description = "Create the Slack listener and notification services. Existing web/tick still run when false."
  type        = bool
  default     = false
}

variable "slack_app_id" {
  description = "Non-secret Slack application ID (A...)."
  type        = string
  default     = ""
}

variable "slack_team_id" {
  description = "Non-secret Slack workspace ID (T...)."
  type        = string
  default     = ""
}

variable "slack_listener_env_file_arn" {
  description = "Private same-account S3 object ARN containing SLACK_APP_TOKEN and SLACK_BOT_TOKEN. Terraform never reads its content."
  type        = string
  default     = ""
}

variable "slack_notify_env_file_arn" {
  description = "Private same-account S3 object ARN containing only SLACK_BOT_TOKEN. Terraform never reads its content."
  type        = string
  default     = ""
}

variable "chat_config_revision" {
  description = "Non-secret revision; change it and use new S3 object keys when rotating Slack configuration."
  type        = string
  default     = "initial"
}

variable "public_base_url" {
  description = "Base URL used in bot web links. Empty uses this project's existing HTTP ALB URL."
  type        = string
  default     = ""
}

variable "release_id" {
  description = "Non-secret commit identifier. Empty uses the source-content hash."
  type        = string
  default     = ""
}
